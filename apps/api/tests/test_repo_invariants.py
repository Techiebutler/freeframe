"""Executable repository invariants converted from unstructured prose rules.

Each test enforces an invariant that previously lived only in AGENTS.md / docs.
When a check fails, the assertion explains the exact invariant and how to fix it.
"""
from __future__ import annotations

import ast
import configparser
import importlib.util
import inspect
import io
import os
import re
import subprocess
import sys
import textwrap
import tokenize
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa
import yaml
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi.routing import APIRoute
from pydantic import ValidationError

from apps.api.database import Base
from apps.api.main import app
import apps.api.models  # noqa: F401 — ensure all ORM tables are registered
from apps.api.models.project import ProjectRole
from apps.api.models.share import ShareLink, SharePermission
from apps.api.routers.setup import CreateSuperAdminRequest
from apps.api.schemas.auth import (
    AcceptInviteRequest,
    ChangePasswordRequest,
    ResetPasswordRequest,
)
from apps.api.schemas.comment import AuthorInfo, GuestAuthorInfo
from apps.api.tasks.celery_app import celery_app
import apps.api.tasks.email_tasks  # noqa: F401
import apps.api.tasks.purge_tasks  # noqa: F401
import apps.api.tasks.transcode_tasks  # noqa: F401

REPO_ROOT = Path(__file__).resolve().parents[3]
API_DIR = REPO_ROOT / "apps" / "api"
PACKAGES_DIR = REPO_ROOT / "packages"
CLI_DIR = REPO_ROOT / "apps" / "cli"
_PRUNE_DIRS = {".git", "node_modules", ".next", ".venv", "__pycache__"}


def _walk_files(root: Path):
    """Yield files under root while pruning heavy/non-repo directories in-place."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _PRUNE_DIRS)
        base = Path(dirpath)
        for name in sorted(filenames):
            yield base / name


# ── 1. Soft delete everywhere ──────────────────────────────────────────────────

def _soft_deletable_model_names() -> set[str]:
    names: set[str] = set()
    for mapper in Base.registry.mappers:
        if "deleted_at" in mapper.local_table.columns:
            names.add(mapper.class_.__name__)
    return names


def _build_parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _enclosing_query_expr(query_call: ast.Call, parents: dict[ast.AST, ast.AST]) -> ast.AST:
    """Climb strictly along the method-call chain around `db.query(...)` (e.g.
    `db.query(Model).join(...).filter(...).first()`), never climbing into an
    outer call that receives the query as an argument or into compound suites."""
    expr: ast.AST = query_call
    while True:
        parent = parents.get(expr)
        if isinstance(parent, ast.Attribute) and parent.value is expr:
            expr = parent
        elif isinstance(parent, ast.Call) and parent.func is expr:
            expr = parent
        else:
            break
    return expr


_OPT_OUT_COMMENT_RE = re.compile(r"^#\s*allow-soft-deleted:\s+\S")


def _is_model_deleted_at(node: ast.AST, model_name: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "deleted_at"
        and isinstance(node.value, ast.Name)
        and node.value.id == model_name
    )


def _is_none_const(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _expr_enforces_active_row(expr: ast.AST, model_name: str) -> bool:
    """True only when `expr` guarantees `<model_name>.deleted_at IS NULL` for
    every returned row (atomic `deleted_at.is_(None)` / `deleted_at == None`,
    a conjunction `and_(...)` / `&` containing one, or a disjunction `or_(...)` / `|`
    where every branch guarantees it). Rejects `.is_not(None)`, `!= None`,
    negations, partial `OR` branches, and nested subqueries."""
    # `<Model>.deleted_at.is_(None)`
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "is_"
        and _is_model_deleted_at(expr.func.value, model_name)
        and len(expr.args) == 1
        and not expr.keywords
        and _is_none_const(expr.args[0])
    ):
        return True

    # `<Model>.deleted_at == None` or `None == <Model>.deleted_at`
    if (
        isinstance(expr, ast.Compare)
        and len(expr.ops) == 1
        and isinstance(expr.ops[0], ast.Eq)
        and len(expr.comparators) == 1
        and (
            (_is_model_deleted_at(expr.left, model_name) and _is_none_const(expr.comparators[0]))
            or (_is_none_const(expr.left) and _is_model_deleted_at(expr.comparators[0], model_name))
        )
    ):
        return True

    # Conjunctions: `and_(...)` / `sa.and_(...)` and `a & b`
    if isinstance(expr, ast.Call):
        fn_name = (
            expr.func.id
            if isinstance(expr.func, ast.Name)
            else expr.func.attr
            if isinstance(expr.func, ast.Attribute)
            else None
        )
        if fn_name == "and_":
            return any(_expr_enforces_active_row(arg, model_name) for arg in expr.args)
        if fn_name == "or_":
            return bool(expr.args) and all(
                _expr_enforces_active_row(arg, model_name) for arg in expr.args
            )
    if isinstance(expr, ast.BinOp):
        if isinstance(expr.op, ast.BitAnd):
            return _expr_enforces_active_row(expr.left, model_name) or _expr_enforces_active_row(
                expr.right, model_name
            )
        if isinstance(expr.op, ast.BitOr):
            return _expr_enforces_active_row(expr.left, model_name) and _expr_enforces_active_row(
                expr.right, model_name
            )

    return False


def _ast_has_deleted_at_filter_predicate(
    query_call: ast.Call,
    chain_expr: ast.AST,
    model_name: str,
) -> bool:
    """True only when a `.filter(...)` or `.where(...)` call directly on
    `query_call`'s own receiver chain enforces `<model_name>.deleted_at IS NULL`
    on every returned row."""
    cur: ast.AST | None = chain_expr
    while cur is not None and cur is not query_call:
        if (
            isinstance(cur, ast.Call)
            and isinstance(cur.func, ast.Attribute)
            and cur.func.attr in ("filter", "where")
        ):
            if any(_expr_enforces_active_row(arg, model_name) for arg in cur.args):
                return True
        if isinstance(cur, ast.Call):
            cur = cur.func
        elif isinstance(cur, ast.Attribute):
            cur = cur.value
        else:
            break
    return False


def _preceding_comment_lines(lines: list[str], start_ln: int, max_above: int = 2) -> list[int]:
    """Return contiguous comment-only 1-based line numbers immediately above `start_ln`."""
    found: list[int] = []
    ln = start_ln - 1
    while ln >= 1 and (start_ln - ln) <= max_above:
        stripped = lines[ln - 1].strip()
        if stripped.startswith("#"):
            found.append(ln)
            ln -= 1
            continue
        break
    return found


def _count_query_calls(node: ast.AST) -> int:
    return sum(
        1
        for child in ast.walk(node)
        if isinstance(child, ast.Call)
        and isinstance(child.func, ast.Attribute)
        and child.func.attr == "query"
    )


def _is_descendant(node: ast.AST, ancestor: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    cur = parents.get(node)
    while cur is not None:
        if cur is ancestor:
            return True
        cur = parents.get(cur)
    return False


def _query_target_models(node: ast.Call, soft_models: set[str]) -> list[str]:
    """Return deduplicated soft-deletable model names referenced directly as `db.query(...)` args."""
    found: list[str] = []
    for arg in node.args:
        name: str | None = None
        if isinstance(arg, ast.Name) and arg.id in soft_models:
            name = arg.id
        elif (
            isinstance(arg, ast.Attribute)
            and isinstance(arg.value, ast.Name)
            and arg.value.id in soft_models
        ):
            name = arg.value.id
        if name and name not in found:
            found.append(name)
    return found


def _find_soft_delete_violations(source: str, filename: str, soft_models: set[str]) -> list[str]:
    tree = ast.parse(source, filename=filename)
    parents = _build_parent_map(tree)
    comment_map = _comment_lines_in_source(source)
    lines = source.splitlines()

    # Precompute every `.query(...)` chain and its line span so every opt-out comment
    # line has at most one unambiguous query owner.
    all_chains: list[tuple[ast.Call, ast.AST, int, int]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "query"
        ):
            chain_expr = _enclosing_query_expr(node, parents)
            start_ln = getattr(chain_expr, "lineno", node.lineno)
            end_ln = getattr(chain_expr, "end_lineno", start_ln) or start_ln
            all_chains.append((node, chain_expr, start_ln, end_ln))

    # Build per-query candidate lines, excluding lines belonging strictly to nested inner
    # queries (both their spans and their immediately preceding comment-only lines).
    claimed_by_query: dict[ast.Call, set[int]] = {}
    line_claimants: dict[int, set[ast.Call]] = {}
    for node, chain_expr, start_ln, end_ln in all_chains:
        nested_owned: set[int] = set()
        for o_node, o_chain, o_start, o_end in all_chains:
            if o_node is node:
                continue
            if _is_descendant(o_chain, chain_expr, parents):
                # Lines strictly inside the outer chain that belong to a nested inner query
                # (or its immediately preceding comments) belong to the inner query, not outer.
                # Keep outer's own start/end lines claimed if shared so single-line nested
                # markers remain ambiguous (claimed by both) and are rejected for both.
                inner_lns = set(range(o_start, o_end + 1)) | set(
                    _preceding_comment_lines(lines, o_start)
                )
                inner_lns.discard(start_ln)
                inner_lns.discard(end_ln)
                nested_owned.update(inner_lns)

        claimed = (set(range(start_ln, end_ln + 1)) - nested_owned) | set(
            _preceding_comment_lines(lines, start_ln)
        )

        # For a single-query parenthesized statement like `x = (\n db.query(...))`
        # or `return (\n db.query(...))`, also claim the statement header line and up
        # to two contiguous comment-only lines above it.
        stmt_anchor: ast.AST = chain_expr
        while stmt_anchor in parents and not isinstance(
            stmt_anchor, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Return, ast.Expr)
        ):
            parent = parents[stmt_anchor]
            if isinstance(parent, (ast.If, ast.For, ast.While, ast.With, ast.FunctionDef, ast.AsyncFunctionDef)):
                break
            stmt_anchor = parent
        if _count_query_calls(stmt_anchor) == 1:
            anchor_ln = getattr(stmt_anchor, "lineno", start_ln)
            claimed.add(anchor_ln)
            claimed.update(_preceding_comment_lines(lines, anchor_ln))

        claimed_by_query[node] = claimed
        for ln in claimed:
            line_claimants.setdefault(ln, set()).add(node)

    violations: list[str] = []
    for node, chain_expr, _start_ln, _end_ln in all_chains:
        target_models = _query_target_models(node, soft_models)
        if not target_models:
            continue

        # A comment line opts out `node` only if `node` is its sole claimant in the file.
        has_opt_out = any(
            line_claimants.get(c_ln) == {node}
            and _OPT_OUT_COMMENT_RE.match(comment_map[c_ln].strip())
            for c_ln in claimed_by_query[node]
            if c_ln in comment_map
        )

        for model_name in target_models:
            if _ast_has_deleted_at_filter_predicate(node, chain_expr, model_name):
                continue
            if has_opt_out:
                continue
            violations.append(
                f"{filename}:{node.lineno} queries {model_name} without {model_name}.deleted_at.is_(None) in .filter()/.where()"
            )
    return violations


def _comment_lines_in_source(source: str) -> dict[int, str]:
    """Map 1-based line numbers to actual Python `# ...` comment text."""
    comments: dict[int, str] = {}
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            comments[tok.start[0]] = tok.string
    return comments


def _ast_calls_function(tree: ast.AST, func_name: str) -> bool:
    """True only when an actual AST Call invokes `func_name(...)` or `*.func_name(...)`."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id == func_name:
            return True
        if isinstance(node.func, ast.Attribute) and node.func.attr == func_name:
            return True
    return False


def test_soft_delete_ast_checker_rejects_bypasses():
    """Verify the AST soft-delete checker rejects non-active predicates, OR branches,
    sorts, nested subqueries, sibling-query bleed, and spoofed opt-outs."""
    models = {"Project", "Asset"}
    # Commented-out predicate
    assert _find_soft_delete_violations(
        "db.query(Project).filter(\n    # Project.deleted_at.is_(None)\n    Project.id == x,\n).first()\n",
        "bad.py",
        models,
    )
    # Sorting on deleted_at without filtering
    assert _find_soft_delete_violations(
        "db.query(Project).order_by(Project.deleted_at.desc()).all()\n",
        "bad.py",
        models,
    )
    # Non-active predicates (is_not / isnot / != None / negated) require explicit opt-out
    for expr in (
        "Project.deleted_at.is_not(None)",
        "Project.deleted_at.isnot(None)",
        "Project.deleted_at != None",
        "~Project.deleted_at.is_(None)",
        "not_(Project.deleted_at.is_(None))",
    ):
        assert _find_soft_delete_violations(
            f"db.query(Project).filter({expr}).all()\n", "bad.py", models
        ), f"Expected violation for {expr}"
    # OR branch that can return deleted rows must be rejected
    assert _find_soft_delete_violations(
        "db.query(Project).filter(or_(Project.deleted_at.is_(None), Project.id == x)).all()\n",
        "bad.py",
        models,
    )
    assert _find_soft_delete_violations(
        "db.query(Project).filter((Project.deleted_at.is_(None)) | (Project.id == x)).all()\n",
        "bad.py",
        models,
    )
    # Nested subquery filter inside order_by must not satisfy the outer query
    assert _find_soft_delete_violations(
        "db.query(Project).order_by(db.query(Project.id).filter(Project.deleted_at.is_(None)).scalar_subquery()).all()\n",
        "bad.py",
        models,
    )
    # Nested EXISTS subquery filter inside outer .filter(...) must not satisfy the outer query
    assert _find_soft_delete_violations(
        "db.query(Project).filter(db.query(Project.id).filter(Project.deleted_at.is_(None)).exists()).all()\n",
        "bad.py",
        models,
    )
    # Nested SQLAlchemy 2.0 select(...).where(...) subquery must not satisfy the outer query
    assert _find_soft_delete_violations(
        "db.query(Project).filter(Project.id.in_(select(Project.id).where(Project.deleted_at.is_(None)))).all()\n",
        "bad.py",
        models,
    )
    # Opt-out comment on an earlier statement must not bleed into the next query
    assert _find_soft_delete_violations(
        "# allow-soft-deleted: earlier statement\na = db.query(Other).all()\nb = db.query(Project).all()\n",
        "bad.py",
        models,
    )
    # Inline opt-out on one query in a multiline tuple must not exempt a sibling query
    assert len(
        _find_soft_delete_violations(
            "pair = (\n    db.query(Asset).all(),  # allow-soft-deleted: first only\n    db.query(Project).all(),\n)\n",
            "bad.py",
            models,
        )
    ) == 1
    # Statement-level opt-out above a multi-query return must not silently exempt all queries inside
    assert len(
        _find_soft_delete_violations(
            "# allow-soft-deleted: ambiguous\nreturn (\n    db.query(Asset).all(),\n    db.query(Project).all(),\n)\n",
            "bad.py",
            models,
        )
    ) == 2
    # Two sibling queries on the same line cannot share a single inline or preceding opt-out
    assert len(
        _find_soft_delete_violations(
            "pair = (db.query(Asset).all(), db.query(Project).all())  # allow-soft-deleted: ambiguous\n",
            "bad.py",
            models,
        )
    ) == 2
    assert len(
        _find_soft_delete_violations(
            "# allow-soft-deleted: ambiguous\npair = (db.query(Asset).all(), db.query(Project).all())\n",
            "bad.py",
            models,
        )
    ) == 2
    # Inline opt-out on an inner nested query must not exempt its unfiltered outer query
    nested_violations = _find_soft_delete_violations(
        "x = db.query(Asset).filter(\n    Asset.id.in_(db.query(Project.id)),  # allow-soft-deleted: inner only\n).all()\n",
        "bad.py",
        models,
    )
    assert len(nested_violations) == 1 and "Asset" in nested_violations[0]
    # Standalone preceding opt-out above an inner nested query must not exempt its outer query
    nested_above = _find_soft_delete_violations(
        "x = db.query(Asset).filter(\n    # allow-soft-deleted: inner only\n    Asset.id.in_(db.query(Project.id)),\n).all()\n",
        "bad.py",
        models,
    )
    assert len(nested_above) == 1 and "Asset" in nested_above[0]
    # Same-line semicolon-separated statements cannot share a single preceding opt-out
    assert len(
        _find_soft_delete_violations(
            "# allow-soft-deleted: ambiguous\na = db.query(Asset).all(); b = db.query(Project).all()\n",
            "bad.py",
            models,
        )
    ) == 2
    # Single-line nested query marker is ambiguous and must reject both queries
    assert len(
        _find_soft_delete_violations(
            "x = db.query(Asset).filter(Asset.id.in_(db.query(Project.id))).all()  # allow-soft-deleted: ambiguous\n",
            "bad.py",
            models,
        )
    ) == 2
    # Multi-model db.query(Asset, Project) checks every direct target model
    multi_model = _find_soft_delete_violations(
        "db.query(Asset, Project).filter(Asset.deleted_at.is_(None)).all()\n",
        "bad.py",
        models,
    )
    assert len(multi_model) == 1 and "Project" in multi_model[0]
    # Non-opt-out comment mentioning allow-soft-deleted
    assert _find_soft_delete_violations(
        "# Do not allow-soft-deleted rows here\ndb.query(Project).all()\n",
        "bad.py",
        models,
    )
    # Proper active-row filters (direct, == None, and_, &, per-query opt-out) pass
    for ok_src in (
        "db.query(Project).filter(Project.deleted_at.is_(None)).all()\n",
        "db.query(Project).where(Project.deleted_at == None).all()\n",
        "db.query(Project).filter(and_(Project.id == x, Project.deleted_at.is_(None))).all()\n",
        "db.query(Project).filter((Project.id == x) & (Project.deleted_at.is_(None))).all()\n",
        "# allow-soft-deleted: audit query\ndb.query(Project).all()\n",
        "pair = (\n    # allow-soft-deleted: first\n    db.query(Asset).all(),\n    # allow-soft-deleted: second\n    db.query(Project).all(),\n)\n",
    ):
        assert not _find_soft_delete_violations(ok_src, "ok.py", models), f"Unexpected violation for {ok_src}"


def test_soft_delete_queries_filter_deleted_at():
    """Every `db.query(Model, ...)` or `db.query(Model.col, ...)` in routers/services
    for a soft-deletable model must enforce `<Model>.deleted_at IS NULL` in `.filter()`
    or `.where()` on its own query chain, unless explicitly opted out with an
    unambiguous `# allow-soft-deleted: <reason>` on the query chain or up to two
    contiguous comment-only lines immediately above it (or above a single-query
    statement).

    Scope note: inspects SQLAlchemy 1.x-style `db.query(...)` direct model/column
    targets in `routers/` and `services/`. It does not inspect aggregate expressions
    like `db.query(func.count(Model.id))`, joined models (`.join(Other)`),
    SQLAlchemy 2.0 `select()`, `db.get()`, or `tasks/`.
    """
    soft_models = _soft_deletable_model_names()
    assert soft_models, "Expected soft-deletable ORM models"

    violations: list[str] = []
    for folder in (API_DIR / "routers", API_DIR / "services"):
        for path in sorted(folder.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            violations.extend(
                _find_soft_delete_violations(source, str(path.relative_to(REPO_ROOT)), soft_models)
            )

    assert not violations, (
        "Soft-delete filter missing (add `.filter(<Model>.deleted_at.is_(None))` or `# allow-soft-deleted: <reason>`):\n"
        + "\n".join(violations)
    )


# ── 2. Timezone-aware datetimes everywhere ─────────────────────────────────────

def test_all_datetime_columns_are_timezone_aware():
    """All SQLAlchemy DateTime columns must specify timezone=True."""
    naive_cols = [
        f"{table.name}.{col.name}"
        for table in Base.metadata.tables.values()
        for col in table.columns
        if isinstance(col.type, sa.DateTime) and not col.type.timezone
    ]
    assert not naive_cols, f"Naive DateTime columns found (use DateTime(timezone=True)): {naive_cols}"


def test_no_naive_utcnow_calls():
    """Compare against datetime.now(timezone.utc), never naive datetime.utcnow()."""
    violations: list[str] = []
    for root in (API_DIR, PACKAGES_DIR, CLI_DIR):
        for path in _walk_files(root):
            if path.suffix != ".py" or "tests" in path.parts or "alembic" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "utcnow":
                    violations.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}")
    assert not violations, f"Naive utcnow() calls found (use datetime.now(timezone.utc)): {violations}"


# ── 3. Alembic single-head migration chain ─────────────────────────────────────

def test_alembic_has_single_head():
    """New migrations must chain onto the single current head (no unmerged branches)."""
    cfg = AlembicConfig(str(API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_DIR / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"Expected exactly 1 Alembic head, found {len(heads)}: {heads}"


# ── 4. Celery tasks route only to consumed worker queues ───────────────────────

def _extract_worker_queues_from_supervisord() -> set[str]:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(REPO_ROOT / "deploy" / "allinone" / "supervisord.conf")
    queues: set[str] = set()
    for section in parser.sections():
        cmd = parser.get(section, "command", fallback="")
        match = re.search(r"-Q\s+([^\s]+)", cmd)
        if match:
            queues.update(q.strip() for q in match.group(1).split(",") if q.strip())
    return queues


def _extract_worker_queues_from_dev_compose() -> set[str]:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8"))
    queues: set[str] = set()
    for svc in (compose.get("services") or {}).values():
        cmd = svc.get("command", "")
        if isinstance(cmd, list):
            cmd = " ".join(cmd)
        match = re.search(r"-Q\s+([^\s]+)", str(cmd))
        if match:
            queues.update(q.strip() for q in match.group(1).split(",") if q.strip())
    return queues


def test_every_celery_task_routes_to_a_consumed_queue():
    """Workers consume only transcoding and email_* queues; unrouted tasks land in `default` and never run."""
    aio_queues = _extract_worker_queues_from_supervisord()
    dev_queues = _extract_worker_queues_from_dev_compose()
    assert aio_queues == dev_queues, f"Worker queues diverge: allinone={aio_queues} vs dev={dev_queues}"
    assert "default" not in aio_queues, "Workers must not silently consume `default`"

    unrouted: list[str] = []
    for name, task in sorted(celery_app.tasks.items()):
        if name.startswith("celery."):
            continue
        opts = {"queue": task.queue} if getattr(task, "queue", None) else {}
        routed = celery_app.amqp.router.route(opts, name)
        queue = routed["queue"].name if hasattr(routed["queue"], "name") else routed["queue"]
        if queue not in aio_queues:
            unrouted.append(f"{name} -> {queue!r}")

    for sched_name, entry in (celery_app.conf.beat_schedule or {}).items():
        task_name = entry["task"]
        task = celery_app.tasks.get(task_name)
        opts = {"queue": task.queue} if task and getattr(task, "queue", None) else {}
        routed = celery_app.amqp.router.route(opts, task_name)
        queue = routed["queue"].name if hasattr(routed["queue"], "name") else routed["queue"]
        if queue not in aio_queues:
            unrouted.append(f"beat:{sched_name} ({task_name}) -> {queue!r}")

    assert not unrouted, f"Celery tasks routed to unconsumed queues (allowed: {sorted(aio_queues)}): {unrouted}"


# ── 5. Share-link security & schema invariants ─────────────────────────────────

def test_share_link_table_enforces_single_asset_or_folder_constraint():
    constraint_names = {c.name for c in ShareLink.__table__.constraints}
    assert "ck_share_link_asset_or_folder" in constraint_names


def test_share_endpoints_security_invariants():
    """All /share/{token} endpoints must keep passwords out of query strings,
    validate the share session on sub-endpoints, and validate asset membership."""
    share_routes = [
        r for r in app.routes
        if isinstance(r, APIRoute) and r.path.startswith("/share/{token}")
    ]
    assert share_routes, "Expected /share/{token} routes"

    for route in share_routes:
        query_param_names = {p.name for p in route.dependant.query_params}
        assert "password" not in query_param_names, (
            f"{route.methods} {route.path} accepts `password` as a query parameter; use X-Share-Password header."
        )

        # Guest sub-endpoints (everything deeper than /share/{token})
        if route.path != "/share/{token}":
            endpoint_tree = ast.parse(textwrap.dedent(inspect.getsource(route.endpoint)))
            assert _ast_calls_function(endpoint_tree, "validate_share_link_with_session"), (
                f"{route.methods} {route.path} must call validate_share_link_with_session"
            )
            param_names = {p.name for p in route.dependant.path_params} | query_param_names
            if "asset_id" in param_names or route.path.endswith(("/comments", "/comment")):
                assert _ast_calls_function(endpoint_tree, "validate_asset_in_share"), (
                    f"{route.methods} {route.path} must call validate_asset_in_share"
                )


# ── 6. People/role model & account validation invariants ───────────────────────

def test_role_and_permission_enums_stay_minimal():
    assert {r.value for r in ProjectRole} == {"owner", "editor"}
    assert {p.value for p in SharePermission} == {"view", "comment"}


@pytest.mark.parametrize(
    ("schema_cls", "kwargs", "field"),
    [
        (CreateSuperAdminRequest, {"setup_token": "t", "email": "a@example.com", "name": "Owner"}, "password"),
        (AcceptInviteRequest, {"token": "t", "name": "Editor"}, "password"),
        (ResetPasswordRequest, {"token": "t"}, "password"),
        (ChangePasswordRequest, {"current_password": "oldpassword"}, "new_password"),
    ],
)
def test_password_setting_schemas_enforce_new_password_bounds(schema_cls, kwargs, field):
    """Every schema that sets a password must enforce NewPassword (8+ chars, <=72 UTF-8 bytes)."""
    with pytest.raises(ValidationError):
        schema_cls(**{**kwargs, field: "short"})
    with pytest.raises(ValidationError):
        schema_cls(**{**kwargs, field: "é" * 37})  # 74 UTF-8 bytes


def test_email_lookups_use_case_insensitive_helpers():
    """Routers must use get_user_by_email / get_email_owner rather than raw `User.email ==`."""
    violations: list[str] = []
    for path in sorted((API_DIR / "routers").glob("*.py")):
        source = path.read_text(encoding="utf-8")
        if re.search(r"\bUser\.email\s*==", source):
            violations.append(str(path.relative_to(REPO_ROOT)))
    assert not violations, (
        f"Direct case-sensitive `User.email ==` lookup in routers (use get_user_by_email / get_email_owner): {violations}"
    )


# ── 7. CLI stdlib-only, Dockerfile bundling, and SKILL.md parity ───────────────

def test_ffd_cli_is_stdlib_only():
    """apps/cli/ffd.py must stay Python stdlib-only so agents can run it anywhere."""
    ffd_path = CLI_DIR / "ffd.py"
    tree = ast.parse(ffd_path.read_text(encoding="utf-8"), filename=str(ffd_path))
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split(".")[0])

    non_stdlib = sorted(imports - sys.stdlib_module_names)
    assert not non_stdlib, f"apps/cli/ffd.py imports non-stdlib modules: {non_stdlib}"


def test_dockerfiles_copy_apps_cli():
    """Both Dockerfiles must copy apps/cli so GET /cli/ffd and GET /cli/guide work."""
    for df in (REPO_ROOT / "Dockerfile.allinone", API_DIR / "Dockerfile"):
        text = df.read_text(encoding="utf-8")
        assert re.search(r"COPY\s+apps/cli\b", text), f"{df.relative_to(REPO_ROOT)} must COPY apps/cli"


def test_shipped_review_skill_matches_ffd_cli():
    """The runtime skill served by /cli/guide must stay in sync with ffd.py commands and exit codes."""
    spec = importlib.util.spec_from_file_location("ffd", CLI_DIR / "ffd.py")
    assert spec and spec.loader
    ffd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ffd)

    parser = ffd.build_parser()
    subparsers_action = next(a for a in parser._actions if getattr(a, "choices", None))
    valid_cmds = set(subparsers_action.choices.keys())

    skill_text = (CLI_DIR / "skills" / "freeframed-review" / "SKILL.md").read_text(encoding="utf-8")
    referenced_cmds = set(re.findall(r"`ffd\s+([a-z0-9_-]+)\b", skill_text))
    unknown = sorted(referenced_cmds - valid_cmds)
    assert not unknown, f"SKILL.md references unknown ffd subcommands: {unknown} (valid: {sorted(valid_cmds)})"
    assert f"Exit codes: {ffd.EXIT_TIMEOUT}" in skill_text
    assert f"{ffd.EXIT_FAILED} means" in skill_text


# ── 8. Guest privacy & documentation link integrity ────────────────────────────

def test_guest_share_comments_never_serialize_private_emails(client, mock_db):
    """Guest-facing comment schemas and serialized /share/{token}/comments payloads
    must include comment authors/bodies while never leaking email addresses."""
    assert "email" not in AuthorInfo.model_fields
    assert "email" not in GuestAuthorInfo.model_fields

    asset_id = uuid.uuid4()
    version_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    guest_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    owner = SimpleNamespace(
        id=owner_id, name="Creator", email="secret-owner@example.com",
        avatar_url=None, avatar_s3_key=None, is_agent=False,
    )
    guest = SimpleNamespace(id=guest_id, name="Client", email="secret-guest@example.com")

    c1 = SimpleNamespace(
        id=uuid.uuid4(), asset_id=asset_id, version_id=version_id, parent_id=None,
        author_id=owner_id, guest_author_id=None, timecode_start=1.0, timecode_end=None,
        body="Creator note", resolved=False, visibility="public", is_cut=False,
        created_at=now, updated_at=now,
    )
    c2 = SimpleNamespace(
        id=uuid.uuid4(), asset_id=asset_id, version_id=version_id, parent_id=None,
        author_id=None, guest_author_id=guest_id, timecode_start=2.0, timecode_end=None,
        body="Guest note", resolved=False, visibility="public", is_cut=False,
        created_at=now, updated_at=now,
    )
    link = SimpleNamespace(id=uuid.uuid4(), asset_id=asset_id, folder_id=None, show_versions=True)
    asset = SimpleNamespace(id=asset_id, name="Cut.mp4")

    mock_db.join.return_value = mock_db
    mock_db.order_by.return_value = mock_db
    mock_db.all.return_value = [c1, c2]

    tree_data = {
        "comments_by_parent": {},
        "annotations": {},
        "attachments": {},
        "reactions": {},
        "users": {owner_id: owner},
        "guests": {guest_id: guest},
    }

    with (
        patch("apps.api.routers.comments.validate_share_link_with_session", return_value=link),
        patch("apps.api.routers.comments._get_asset", return_value=asset),
        patch("apps.api.routers.comments.validate_asset_in_share", return_value=None),
        patch("apps.api.routers.comments._fetch_comment_tree_data", return_value=tree_data),
    ):
        resp = client.get("/share/tok-privacy/comments")

    assert resp.status_code == 200
    payload = resp.json()
    assert len(payload) == 2
    assert "Creator note" in resp.text and "Client" in resp.text
    assert "secret-owner@example.com" not in resp.text
    assert "secret-guest@example.com" not in resp.text


def test_no_broken_local_markdown_and_compose_doc_links():
    """Relative file links across all repo markdown files and docker-compose comments must resolve."""
    spec = importlib.util.spec_from_file_location(
        "check_doc_links", REPO_ROOT / "scripts" / "check_doc_links.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    broken = mod.find_broken_doc_links(REPO_ROOT)
    assert not broken, f"Broken local doc links: {broken}"


def test_doc_link_checker_handles_badges_refs_and_fenced_code(tmp_path):
    """Doc link checker validates linked badges and reference links while ignoring fenced code."""
    spec = importlib.util.spec_from_file_location(
        "check_doc_links", REPO_ROOT / "scripts" / "check_doc_links.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    (tmp_path / "ok.md").write_text("ok\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "\n".join(
            [
                "[![badge](./missing-badge.svg)](./missing-target.md)",
                "[![ok](https://example.com/b.svg)](./ok.md)",
                "See [guide][g], [next][n], and `[inline](./ignored-inline.md)` or ```inline```.",
                "Real link after inline triple-backtick: [broken](./missing-after-span.md).",
                "",
                "[^1]: See the docs footnote (not a link).",
                "[g]: ./missing-ref.md",
                "[n]:",
                "    ./missing-next-line-ref.md",
                "[okref]: ./ok.md",
                "",
                "```markdown",
                "[example](./ignored-fenced.md)",
                "[fencedref]: ./ignored-fenced-ref.md",
                "```",
                "",
                "> ```markdown",
                "> > ```",
                "> [quoted](./ignored-quoted-fenced.md)",
                "> ```",
                "",
                "> [bqref]:",
                ">   ./missing-bq-next-line.md",
                "",
                "1. Step with 4-space indented fence:",
                "    ```markdown",
                "    [indented](./ignored-list-fenced.md)",
                "    ```",
                "",
                "<!--",
                "```",
                "[commented](./ignored-html-comment.md)",
                "-->",
                "Visible after comment fence: [broken](./missing-after-html-comment.md)",
                "",
                "    ```",
                "    [indented-code](./ignored-indented-code.md)",
                "",
                "Visible after indented code block: [broken](./missing-after-indented-code.md)",
                "",
                r"Escaped \<!-- opener and mid-line <!-- must not hide [broken](./missing-after-escaped-comment.md)",
                "",
                "- list item with unclosed fence",
                "  ```",
                "  [in-list-fence](./ignored-unclosed-list-fence.md)",
                "Visible after list ends: [broken](./missing-after-list-fence.md)",
                "",
                "> <!--",
                "> unclosed blockquoted comment",
                "",
                "Visible after blockquote ends: [broken](./missing-after-bq-comment.md)",
                "",
                "- list item with unclosed HTML comment",
                "  <!--",
                "  note inside list comment",
                "",
                "Visible after list comment ends: [broken](./missing-after-list-comment.md)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    broken = mod.find_broken_doc_links(tmp_path)
    assert set(broken) == {
        "README.md -> ./missing-target.md",
        "README.md -> ./missing-badge.svg",
        "README.md -> ./missing-ref.md",
        "README.md -> ./missing-next-line-ref.md",
        "README.md -> ./missing-after-span.md",
        "README.md -> ./missing-bq-next-line.md",
        "README.md -> ./missing-after-html-comment.md",
        "README.md -> ./missing-after-indented-code.md",
        "README.md -> ./missing-after-escaped-comment.md",
        "README.md -> ./missing-after-list-fence.md",
        "README.md -> ./missing-after-bq-comment.md",
        "README.md -> ./missing-after-list-comment.md",
    }


# ── 9. pnpm-only lockfile guard ────────────────────────────────────────────────

def test_no_npm_or_yarn_lockfiles():
    """Use pnpm only; never commit package-lock.json or yarn.lock."""
    forbidden_names = {"package-lock.json", "yarn.lock"}
    if (REPO_ROOT / ".git").exists():
        tracked = subprocess.check_output(
            ["git", "ls-files"], cwd=REPO_ROOT, text=True,
        ).splitlines()
        forbidden = [p for p in tracked if Path(p).name in forbidden_names]
    else:
        forbidden = [
            str(path.relative_to(REPO_ROOT))
            for path in _walk_files(REPO_ROOT)
            if path.name in forbidden_names
        ]
    assert not forbidden, f"Forbidden tracked lockfiles present (use pnpm only): {forbidden}"
    assert (REPO_ROOT / "apps" / "web" / "pnpm-lock.yaml").is_file()
