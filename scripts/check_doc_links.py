#!/usr/bin/env python3
"""Verify relative local links in markdown docs and docker-compose comments resolve."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

PRUNE_DIRS = {".git", "node_modules", ".next", ".venv", "__pycache__"}
_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_MD_REF_RE = re.compile(r"\b([A-Za-z0-9_./-]+\.md)(?:#[^\s)]+)?\b")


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
            text = md.read_text(encoding="utf-8")
            for match in _LINK_RE.finditer(text):
                raw_target = match.group(1).strip()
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
