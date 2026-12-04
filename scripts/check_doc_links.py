#!/usr/bin/env python3
"""Verify relative local links in markdown docs and docker-compose comments resolve."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

PRUNE_DIRS = {".git", "node_modules", ".next", ".venv", "__pycache__"}
# Match standard markdown links, linked badges like [![alt](img)](target),
# nested images, and reference-style link definitions (`[label]: target`,
# including next-line and blockquoted destinations, excluding footnotes `[^1]:`).
_LINK_RE = re.compile(r"\[(?:[^\[\]]|\[[^\]]*\])*\]\(([^)]+)\)")
_IMAGE_LINK_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
_REF_LINK_RE = re.compile(
    r"^[ \t]{0,3}(?:>[ \t]?)*\[(?!\^)[^\]]+\]:[ \t]*(?:\n[ \t]{0,3}(?:>[ \t]?)*[ \t]*)?(<[^>]+>|\S+)",
    re.MULTILINE,
)
_BQ_PREFIX_RE = re.compile(r"^(?:[ \t]{0,3}>[ \t]?)*")
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_LIST_MARKER_RE = re.compile(r"^([ \t]*)(?:[-+*]|\d{1,9}[.)])[ \t]+")
_ATX_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}(?:[ \t]|$)")
_INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)+\1")
_HTML_COMMENT_RE = re.compile(r"(?<!\\)<!--.*?-->")
_MD_REF_RE = re.compile(r"\b([A-Za-z0-9_./-]+\.md)(?:#[^\s)]+)?\b")


def _leading_indent(s: str) -> int:
    expanded = s.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(" "))


def _strip_markdown_code(text: str) -> str:
    """Remove fenced code blocks (including blockquoted/list-indented fences),
    standalone 4-space indented code blocks, inline code spans, and HTML comments
    so non-rendered examples are skipped without swallowing subsequent links."""
    out_lines: list[str] = []
    in_fence_char: str | None = None
    in_fence_len = 0
    in_fence_bq = 0
    in_fence_max_indent = 3
    in_fence_list_indent: int | None = None
    in_html_comment = False
    in_comment_bq = 0
    in_comment_list_indent: int | None = None
    list_indent: int | None = None
    prev_bq_depth = 0
    prev_blank_or_indented = True

    for line in text.splitlines():
        bq_match = _BQ_PREFIX_RE.match(line)
        bq_prefix = bq_match.group(0) if bq_match else ""
        bq_depth = bq_prefix.count(">")
        rest = line[len(bq_prefix) :]
        fence_match = _FENCE_RE.match(rest)

        if bq_depth != prev_bq_depth:
            list_indent = None
            prev_bq_depth = bq_depth

        # 1. Inside an open fenced code block: HTML comments and list markers are literal.
        # Exiting the containing blockquote or list item closes the fence per CommonMark.
        if in_fence_char is not None:
            exited_bq = bq_depth < in_fence_bq
            exited_list = (
                in_fence_list_indent is not None
                and bool(rest.strip())
                and _leading_indent(rest) < in_fence_list_indent
            )
            if exited_bq or exited_list:
                in_fence_char = None
                in_fence_len = 0
                in_fence_bq = 0
                in_fence_list_indent = None
                if exited_list:
                    list_indent = None
            else:
                if (
                    bq_depth == in_fence_bq
                    and fence_match
                    and _leading_indent(rest) <= in_fence_max_indent
                    and fence_match.group(1)[0] == in_fence_char
                    and len(fence_match.group(1)) >= in_fence_len
                    and rest[fence_match.end() :].strip() == ""
                ):
                    in_fence_char = None
                    in_fence_len = 0
                    in_fence_bq = 0
                    in_fence_list_indent = None
                    prev_blank_or_indented = True
                out_lines.append("")
                continue

        # 2. Inside a multiline HTML comment block: never interpret fences or links until
        # `-->` or exiting the enclosing blockquote / list item (CommonMark §4.6).
        if in_html_comment:
            exited_comment_bq = bq_depth < in_comment_bq
            exited_comment_list = (
                in_comment_list_indent is not None
                and bool(rest.strip())
                and _leading_indent(rest) < in_comment_list_indent
            )
            if exited_comment_bq or exited_comment_list:
                in_html_comment = False
                in_comment_bq = 0
                in_comment_list_indent = None
                if exited_comment_list:
                    list_indent = None
            else:
                if "-->" in rest:
                    in_html_comment = False
                    in_comment_bq = 0
                    in_comment_list_indent = None
                out_lines.append("")
                continue

        if not rest.strip():
            prev_blank_or_indented = True
            out_lines.append("")
            continue

        indent = _leading_indent(rest)
        if list_indent is not None and indent < list_indent and not _LIST_MARKER_RE.match(rest):
            list_indent = None

        max_fence_indent = (list_indent + 3) if list_indent is not None else 3

        # 3. CommonMark §4.6 HTML comment block opener: must start with unescaped `<!--`
        # at block start (after optional blockquote prefix and <= max_fence_indent spaces).
        stripped_rest = rest.lstrip(" \t")
        if indent <= max_fence_indent and stripped_rest.startswith("<!--"):
            if stripped_rest.find("-->", 4) == -1:
                in_html_comment = True
                in_comment_bq = bq_depth
                in_comment_list_indent = list_indent
            prev_blank_or_indented = True
            out_lines.append("")
            continue

        # 4. Fenced code block opener (requires <= 3 spaces, or <= list_indent + 3 inside a list).
        if fence_match and indent <= max_fence_indent:
            ch = fence_match.group(1)[0]
            info = rest[fence_match.end() :]
            # CommonMark §4.5: backtick fence info strings cannot contain backticks.
            if ch != "`" or "`" not in info:
                in_fence_char = ch
                in_fence_len = len(fence_match.group(1))
                in_fence_bq = bq_depth
                in_fence_max_indent = max_fence_indent
                in_fence_list_indent = list_indent
                prev_blank_or_indented = False
                out_lines.append("")
                continue

        # 5. Standalone 4-space indented code block (CommonMark §4.4, outside list context).
        if list_indent is None and indent >= 4 and prev_blank_or_indented:
            prev_blank_or_indented = True
            out_lines.append("")
            continue

        list_match = _LIST_MARKER_RE.match(rest)
        if list_match:
            list_indent = len(rest[: list_match.end()].expandtabs(4))

        prev_blank_or_indented = bool(_ATX_HEADING_RE.match(rest))

        # 6. Normal text line: strip inline code spans and same-line unescaped HTML comments.
        # Bare mid-line or escaped `\<!--` never opens a multiline comment block.
        cleaned = _INLINE_CODE_RE.sub("", line)
        cleaned = _HTML_COMMENT_RE.sub("", cleaned)
        out_lines.append(cleaned)

    return "\n".join(out_lines)


def find_broken_doc_links(root: Path) -> list[str]:
    root = root.resolve()
    broken: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in PRUNE_DIRS)
        base = Path(dirpath)
        for name in sorted(filenames):
            if not name.endswith(".md"):
                continue
            md = base / name
            text = _strip_markdown_code(md.read_text(encoding="utf-8"))
            seen_raw: set[str] = set()
            for pattern in (_LINK_RE, _IMAGE_LINK_RE, _REF_LINK_RE):
                for match in pattern.finditer(text):
                    raw_target = match.group(1).strip()
                    if raw_target in seen_raw:
                        continue
                    seen_raw.add(raw_target)
                    # CommonMark angle-bracket destinations may contain spaces; otherwise strip optional title.
                    if raw_target.startswith("<") and ">" in raw_target:
                        target = raw_target[1 : raw_target.index(">")].strip()
                    else:
                        target = raw_target.split(None, 1)[0] if raw_target else ""
                    if not target or target.startswith(("http://", "https://", "mailto:", "#")):
                        continue
                    rel_path = target.split("#", 1)[0]
                    if not rel_path:
                        continue
                    if not (md.parent / rel_path).resolve().exists():
                        broken.append(f"{md.relative_to(root)} -> {target}")

    for compose in sorted(root.glob("docker-compose*.yml")):
        text = compose.read_text(encoding="utf-8")
        for match in _MD_REF_RE.finditer(text):
            ref = match.group(1)
            if not (root / ref).exists():
                broken.append(f"{compose.relative_to(root)} -> {ref}")

    return broken


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    broken = find_broken_doc_links(root)
    if broken:
        print("Broken local doc links:\n" + "\n".join(broken), file=sys.stderr)
        return 1
    print("All local markdown and compose doc links resolved.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
