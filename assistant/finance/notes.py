"""Lists in finance notes, edited one `- {...}` line at a time."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from ..vault.frontmatter import Document, FrontmatterError, parse_yaml, to_jsonable
from .model import FinanceError


def edit_list(
    doc: Document,
    key: str,
    matches: Callable[[dict[str, Any]], bool],
    item: dict[str, Any] | None,
    *,
    adding: bool,
) -> None:
    """Add `item`, or change (None: take out) the one that matches. The other lines, unknown
    keys and comments stay. What isn't written as one line per item is left for Obsidian."""
    lines = doc.lines
    start = next((i for i, line in enumerate(lines) if line.startswith(f"{key}:")), None)
    if start is None:
        if not adding:
            raise FinanceError(f"'{key}' em formato inesperado: edite no Obsidian")
        doc.has_frontmatter = True
        start = len(lines)
        while start and not lines[start - 1].strip():
            start -= 1
        lines.insert(start, f"{key}:")
    else:
        value = lines[start].split(":", 1)[1].strip()
        if value == "[]":
            lines[start] = f"{key}:"
        elif value and not value.startswith("#"):
            raise FinanceError(f"'{key}' em formato de uma linha: edite no Obsidian")
    last, indent = start, None
    for i in range(start + 1, len(lines)):
        line = lines[i]
        stripped = line.lstrip()
        if line and line == stripped and not stripped.startswith(("-", "#")):
            break  # the next key
        if not stripped or stripped.startswith("#"):
            continue
        last = i
        if not stripped.startswith("- "):
            continue
        depth = line[: len(line) - len(stripped)]
        if indent is None:
            indent = depth
        if adding or depth != indent or not stripped.startswith("- {"):
            continue
        try:
            current = to_jsonable(parse_yaml(stripped[2:]))
        except FrontmatterError:
            continue
        if isinstance(current, dict) and matches(current):
            if item is None:
                del lines[i]
            elif (merged := {**current, **item}) != current:
                lines[i] = f"{indent}- {_flow(merged)}"
            return
    if not adding:
        raise FinanceError(f"'{key}' tem um item escrito em várias linhas: edite no Obsidian")
    assert item is not None
    lines.insert(last + 1, f"{'  ' if indent is None else indent}- {_flow(item)}")


def _flow(item: dict[str, Any]) -> str:
    body = ", ".join(f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in item.items())
    return f"{{{body}}}"
