#!/usr/bin/env python3
"""Verify relative local links in markdown docs and docker-compose comments resolve."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

PRUNE_DIRS = {".git", "node_modules", ".next", ".venv", "__pycache__"}
# Match standard markdown links, linked badges like [![alt](img)](target),
# nested images, and reference-style link definitions (`[label]: target`).
_LINK_RE = re.compile(r"\[(?:[^\[\]]|\[[^\]]*\])*\]\(([^)]+)\)")
_IMAGE_LINK_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
_REF_LINK_RE = re.compile(r"^[ \t]{0,3}\[[^\]]+\]:[ \t]*(<[^>]+>|\S+)", re.MULTILINE)
_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)+\1")
_MD_REF_RE = re.compile(r"\b([A-Za-z0-9_./-]+\.md)(?:#[^\s)]+)?\b")


def _strip_markdown_code(text: str) -> str:
    """Remove fenced code blocks and inline code spans so code examples are not checked as links."""
    out_lines: list[str] = []
    in_fence_char: str | None = None
    in_fence_len = 0
    for line in text.splitlines():
        m = _FENCE_RE.match(line)
        if in_fence_char is None:
            if m:
                in_fence_char = m.group(1)[0]
                in_fence_len = len(m.group(1))
                out_lines.append("")
                continue
            out_lines.append(_INLINE_CODE_RE.sub("", line))
        else:
            if (
                m
                and m.group(1)[0] == in_fence_char
                and len(m.group(1)) >= in_fence_len
                and line[m.end() :].strip() == ""
            ):
                in_fence_char = None
                in_fence_len = 0
            out_lines.append("")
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
