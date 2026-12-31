"""A task note, edited without losing what was typed by hand.

Beyond the vault's line-level editing (vault/frontmatter.py), a task note:

- keeps the comment at the end of a line whose value changes;
- edits a list of mappings (`planejamentos`) one item or field at a time, so other
  items, their order, comments and unknown keys keep their bytes;
- reads a date that doesn't exist as text, so validation can name the field
  instead of losing the whole task.

Every list edit is read back. If the result isn't exactly the intended data the
list is written again as a block, or, if that would lose a comment, refused.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from typing import Any

from ..vault.frontmatter import Document, FrontmatterError, format_scalar, parse_yaml, to_jsonable

_ITEM = re.compile(r"^( *)-( +|$)")
_COMMENT_START = re.compile(r"[ \t]+#")


def _substantive(line: str) -> bool:
    text = line.strip()
    return bool(text) and not text.startswith("#")


def trailing_comment(line: str) -> str:
    """The ' # comment' that ends a 'key: value' line, or ''."""
    marks = list(_COMMENT_START.finditer(line))
    if not marks:
        return ""
    try:
        whole = parse_yaml(line.strip(), impossible_dates=True)
    except FrontmatterError:
        return ""
    for mark in marks:
        try:
            if parse_yaml(line[: mark.start()].strip(), impossible_dates=True) == whole:
                return line[mark.start() :]
        except FrontmatterError:
            continue  # that '#' is inside quotes
    return ""


def _inline(value: Any) -> str:
    if isinstance(value, dict | list):
        return json.dumps(to_jsonable(value), ensure_ascii=False)  # JSON is YAML
    return format_scalar(value)


def _block_item(item: dict[str, Any], indent: str) -> list[str]:
    lines = [f"{indent}  {key}: {_inline(value)}" for key, value in item.items()]
    lines[0] = f"{indent}- {lines[0][len(indent) + 2 :]}"
    return lines


class TaskDocument(Document):
    keeps_impossible_dates = True

    def set(
        self,
        key: str,
        value: Any,
        *,
        after: list[str] | tuple[str, ...] = (),
        before: list[str] | tuple[str, ...] = (),
        current: dict[str, Any] | None = None,
    ) -> bool:
        found = [(s, e) for k, s, e in self._spans() if k == key]
        comment = ""
        if len(found) == 1 and found[0][1] - found[0][0] == 1:
            comment = trailing_comment(self.lines[found[0][0]])
        changed = super().set(key, value, after=after, before=before, current=current)
        if changed and comment:
            self.lines[found[0][0]] += comment
        return changed

    # ---- lists of mappings -------------------------------------------------

    def set_item(self, key: str, index: int, name: str, value: Any) -> bool:
        """Change or add one field of one item."""
        items = self._items(key)
        if name in items[index] and to_jsonable(items[index][name]) == to_jsonable(value):
            return False
        wanted = [dict(item) for item in items]
        wanted[index][name] = value
        self._apply(key, wanted, lambda: self._write_field(key, index, name, value))
        return True

    def unset_item(self, key: str, index: int, name: str) -> bool:
        """Remove one field of one item."""
        items = self._items(key)
        if name not in items[index]:
            return False
        wanted = [dict(item) for item in items]
        del wanted[index][name]
        self._apply(key, wanted, lambda: self._write_without_field(key, index, name))
        return True

    def add_item(self, key: str, item: dict[str, Any], after: Sequence[str] = ()) -> None:
        items = self._items(key)
        self._apply(key, [*items, item], lambda: self._write_new(key, item, bool(items), after))

    def remove_item(self, key: str, index: int) -> None:
        items = self._items(key)
        wanted = [item for n, item in enumerate(items) if n != index]
        self._apply(key, wanted, lambda: self._write_without(key, index, bool(wanted)))

    def _items(self, key: str) -> list[dict[str, Any]]:
        items = self.data().get(key)
        if items is None:
            return []
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise FrontmatterError(f"'{key}' não é uma lista de itens")
        return items

    def _span(self, key: str) -> tuple[int, int] | None:
        found = [(s, e) for k, s, e in self._spans() if k == key]
        if len(found) > 1:
            raise FrontmatterError(f"chave repetida no frontmatter: {key}")
        return found[0] if found else None

    def _apply(self, key: str, wanted: list[dict], write: Callable[[], bool]) -> None:
        expected = to_jsonable({**self.data(), key: wanted})
        before = list(self.lines)
        if write() and self._reads_as(expected):
            return
        self.lines = before
        span = self._span(key)
        if span is not None:
            s, e = span
            if any(line.lstrip().startswith("#") or " #" in line for line in self.lines[s:e]):
                raise FrontmatterError(
                    f"'{key}' está num formato que a app não altera sem perder comentários;"
                    " edite a nota no Obsidian"
                )
            block = [f"{key}:"] if wanted else [f"{key}: []"]
            for item in wanted:
                block.extend(_block_item(item, "  "))
            self.lines[s:e] = block
            if self._reads_as(expected):
                return
            self.lines = before
        raise FrontmatterError(f"não foi possível alterar '{key}' com segurança")

    def _reads_as(self, expected: dict[str, Any]) -> bool:
        try:
            return to_jsonable(self.data()) == expected
        except FrontmatterError:
            return False

    def _blocks(self, key: str) -> tuple[str, list[tuple[int, int]]] | None:
        """(indent, line range of each item) of a list written as a block."""
        span = self._span(key)
        if span is None:
            return None
        s, e = span
        rest = self.lines[s].partition(":")[2].strip()
        if rest and not rest.startswith("#"):
            return None
        first = next((line for line in self.lines[s + 1 : e] if _substantive(line)), "")
        found = _ITEM.match(first)
        if not found:
            return None
        indent = found.group(1)
        starts = [
            n for n in range(s + 1, e) if (m := _ITEM.match(self.lines[n])) and m.group(1) == indent
        ]
        return indent, list(zip(starts, [*starts[1:], e], strict=True))

    def _write_field(self, key: str, index: int, name: str, value: Any) -> bool:
        found = self._blocks(key)
        if not found or index >= len(found[1]):
            return False
        start, end = found[1][index]
        head = re.match(r"^( *- +)([^\s#])", self.lines[start])
        if head:
            column = len(head.group(1))
        else:
            body = next((x for x in self.lines[start + 1 : end] if _substantive(x)), None)
            if body is None:
                return False
            column = len(body) - len(body.lstrip(" "))
        field = re.compile(
            rf"(['\"]?){re.escape(name)}\1:[ \t]+"
            r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s#'\"{\[|>&*!][^#]*?)"
            r"(?:[ \t]+#.*|[ \t]*)"
        )
        for n in range(start, end):
            line = self.lines[n]
            if n == start:
                if not head:
                    continue
            elif len(line) - len(line.lstrip(" ")) != column:
                continue
            if empty := re.fullmatch(rf"{re.escape(name)}:([ \t]+#.*|[ \t]*)", line[column:]):
                note = empty.group(1).rstrip()
                self.lines[n] = f"{line[:column]}{name}: {format_scalar(value)}{note}"
                return True
            if m := field.fullmatch(line[column:]):
                old, text = m.group("value"), format_scalar(value)
                if old[0] in "'\"" and text[0] not in "'\"":
                    text = f"{old[0]}{text}{old[0]}"  # the quotes they were typed with
                a, b = (column + i for i in m.span("value"))
                self.lines[n] = line[:a] + text + line[b:]
                return True
        last = max(n for n in range(start, end) if _substantive(self.lines[n]))
        self.lines.insert(last + 1, f"{' ' * column}{name}: {_inline(value)}")
        return True

    def _write_without_field(self, key: str, index: int, name: str) -> bool:
        found = self._blocks(key)
        if not found or index >= len(found[1]):
            return False
        start, end = found[1][index]
        field = re.compile(rf" *(['\"]?){re.escape(name)}\1:(?:[ \t].*|$)")
        for n in range(start + 1, end):  # the line with the dash holds the item
            if field.match(self.lines[n]):
                del self.lines[n]
                return True
        return False

    def _write_new(self, key: str, item: dict, has_items: bool, after: Sequence[str]) -> bool:
        span = self._span(key)
        if span is None:
            ends = {k: e for k, _, e in self._spans()}
            anchors = [ends[k] for k in after if k in ends]
            pos = max(anchors) if anchors else len(self.lines)
            self.lines[pos:pos] = [f"{key}:", *_block_item(item, "  ")]
            self.has_frontmatter = True
            return True
        s, e = span
        if not has_items:
            head = f"{key}:{trailing_comment(self.lines[s])}"
            self.lines[s : s + 1] = [head, *_block_item(item, "  ")]
            return True
        found = self._blocks(key)
        if not found:
            return False
        last = max(n for n in range(s + 1, e) if _substantive(self.lines[n]))
        self.lines[last + 1 : last + 1] = _block_item(item, found[0])
        return True

    def _write_without(self, key: str, index: int, items_left: bool) -> bool:
        found = self._blocks(key)
        if not found or index >= len(found[1]):
            return False
        start, end = found[1][index]
        for n in range(end - 1, start - 1, -1):
            if _substantive(self.lines[n]):  # comments and blank lines stay
                del self.lines[n]
        if not items_left and (span := self._span(key)):
            self.lines[span[0]] = f"{key}: []{trailing_comment(self.lines[span[0]])}"
        return True
