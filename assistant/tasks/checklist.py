"""The '## Checklist' section of a task: its subtasks, one markdown checkbox per line.

    ## Checklist
    - [x] Capítulo 1
    - [ ] Capítulo 2

Only this section counts: checkboxes anywhere else in a note are just text. Items
have no IDs. A checklist version keeps a number and label tied to the list the
caller saw, even when multiple items have the same label.

Pure functions over a note's body. Each edit changes only the lines it is about.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass

from .history import history_start
from .model import TaskError, one_line

CHECKLIST_HEADING = "## Checklist"
MAX_TEXT = 500
_ITEM = re.compile(
    r"^(?P<indent>[ \t]*)(?P<bullet>[-*+]|\d+[.)])(?P<gap>[ \t]+)\[(?P<mark>.)\](?P<text>[ \t]+.*)$"
)
_HEADING = re.compile(r"^#{1,2} ")
_FENCE = re.compile(r"^\s*(```|~~~)")
_NOTES_HEADING = "## notas"
_NOTES_BOUNDARY = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+|<!--|%%|!?\[\[|\[[^]]+\]:|!?\[[^]]+\]\([^)]+\)\s*$)"
)
_COMMENT = re.compile(r"<!--|%%")


@dataclass(frozen=True)
class Item:
    number: int  # from 1, in the order of the note
    text: str
    done: bool
    depth: int  # columns of indentation
    line: int  # in the body


def _outside_fences(lines: list[str]) -> list[bool]:
    out, fence = [], None
    for line in lines:
        mark = _FENCE.match(line)
        if mark and fence is None:
            fence = mark.group(1)
            out.append(False)
        elif mark and mark.group(1) == fence:
            fence = None
            out.append(False)
        else:
            out.append(fence is None)
    return out


def _span(lines: list[str]) -> tuple[int, int] | None:
    """The section's lines: its heading, and where the next section starts."""
    plain = _outside_fences(lines)
    start = next(
        (
            n
            for n, line in enumerate(lines)
            if plain[n] and line.strip().casefold() == CHECKLIST_HEADING.casefold()
        ),
        None,
    )
    if start is None:
        return None
    end = next(
        (n for n in range(start + 1, len(lines)) if plain[n] and _HEADING.match(lines[n])),
        len(lines),
    )
    return start, end


def has_checklist(body: str) -> bool:
    return _span(body.split("\n")) is not None


def _depth(line: str) -> int:
    text = line.expandtabs(4)
    return len(text) - len(text.lstrip(" "))


def checklist_items(body: str) -> list[Item]:
    lines = body.split("\n")
    span = _span(lines)
    if span is None:
        return []
    plain = _outside_fences(lines)
    out: list[Item] = []
    for n in range(span[0] + 1, span[1]):
        found = _ITEM.match(lines[n]) if plain[n] else None
        if found and (text := one_line(found["text"])):
            out.append(
                Item(len(out) + 1, text, found["mark"] in "xX", _depth(found["indent"] + "-"), n)
            )
    return out


def progress(body: str) -> tuple[int, int]:
    """(done, total). (0, 0) without a checklist."""
    items = checklist_items(body)
    return sum(item.done for item in items), len(items)


def progress_text(body: str) -> str | None:
    done, total = progress(body)
    return f"{done}/{total}" if total else None


def find_item(body: str, text: str, number: int | None = None, *, exact: bool = False) -> Item:
    """The item the caller saw: the number tells repeated texts apart."""
    items, wanted = checklist_items(body), one_line(text)
    if number is not None and 1 <= number <= len(items) and items[number - 1].text == wanted:
        return items[number - 1]
    if exact and number is not None:
        raise TaskError("a subtarefa mudou; atualize a checklist e tente de novo")
    same = [item for item in items if item.text == wanted]
    if len(same) == 1:
        return same[0]
    if same:
        numbers = ", ".join(str(item.number) for item in same)
        raise TaskError(f"há mais de uma subtarefa “{wanted}”; diga qual (número {numbers})")
    raise TaskError(f"a subtarefa “{wanted}” não está mais na checklist; atualize e tente de novo")


def item_text(value: object) -> str:
    text = one_line(value)
    if not text:
        raise TaskError("escreva a subtarefa")
    if len(text) > MAX_TEXT:
        raise TaskError(f"subtarefa longa demais (no máximo {MAX_TEXT} caracteres)")
    return text


def _end_of_item(lines: list[str], item: Item, limit: int) -> int:
    """After an item's own lines: the indented text below it, not its sub-items."""
    end = item.line + 1
    while (
        end < limit
        and lines[end].strip()
        and _depth(lines[end]) > item.depth
        and not _ITEM.match(lines[end])
    ):
        end += 1
    return end


def add_items(
    body: str, texts: Iterable[object], *, at: int | None = None, done: bool = False
) -> str:
    """New items at the end, or before the item with number `at`."""
    new = [item_text(text) for text in texts]
    if not new:
        raise TaskError("informe ao menos uma subtarefa")
    mark = "x" if done else " "
    lines = body.split("\n")
    span = _span(lines)
    if span is None:
        block = "\n".join([CHECKLIST_HEADING, *(f"- [{mark}] {text}" for text in new)])
        start = history_start(body)
        head = (body if start < 0 else body[:start]).rstrip("\n")
        tail = "" if start < 0 else body[start:]
        return "\n\n".join(part for part in (head, block, tail) if part) + ("" if tail else "\n")
    items = checklist_items(body)
    if not items:
        at_line, indent, bullet = span[0] + 1, "", "-"
    else:
        before = items[at - 1] if at is not None and 1 <= at <= len(items) else None
        # Last, but at the outer level: after a nested item the new one isn't its sibling.
        model = before or min(items, key=lambda item: item.depth)
        found = _ITEM.match(lines[model.line])
        indent = found["indent"]
        bullet = found["bullet"] if found["bullet"] in "-*+" else "-"
        at_line = before.line if before else _end_of_item(lines, items[-1], span[1])
    lines[at_line:at_line] = [f"{indent}{bullet} [{mark}] {text}" for text in new]
    if not items and at_line + len(new) < len(lines) and _HEADING.match(lines[at_line + len(new)]):
        lines.insert(at_line + len(new), "")
    out = "\n".join(lines)
    return out if out.endswith("\n") else out + "\n"


def change_item(body: str, item: Item, text: object = None, done: bool | None = None) -> str:
    lines = body.split("\n")
    found = _ITEM.match(lines[item.line])
    start, end = found.span("text")
    line = lines[item.line]
    if text is not None and item_text(text) != item.text:
        line = f"{line[:start]} {item_text(text)}{line[end:]}"
    if done is not None and done != item.done:
        at = found.start("mark")
        line = f"{line[:at]}{'x' if done else ' '}{line[at + 1 :]}"
    lines[item.line] = line
    return "\n".join(lines)


def remove_item(body: str, item: Item) -> str:
    """Removes one item and the text under it. Its sub-items take its place."""
    lines = body.split("\n")
    span = _span(lines)
    end = _end_of_item(lines, item, span[1])
    below = end
    while below < span[1] and lines[below].strip() and _depth(lines[below]) > item.depth:
        below += 1
    children = lines[end:below]
    if children:
        extra = _depth(children[0]) - item.depth
        children = [
            " " * max(item.depth, _depth(line) - extra) + line.lstrip(" \t") for line in children
        ]
    lines[item.line : below] = children
    return "\n".join(lines)


def removed_text(body: str, item: Item) -> str:
    """All that `remove_item` takes away, as one line for the history."""
    lines = body.split("\n")
    end = _end_of_item(lines, item, _span(lines)[1])
    return one_line(" ".join([item.text, *lines[item.line + 1 : end]]))


# ---- a recurring task starts its next occurrence unchecked ---------------------------


def fingerprint(body: str) -> str:
    """Tells whether the items are still the same ones, whatever is checked."""
    texts = "\n".join(item.text for item in checklist_items(body))
    return hashlib.sha256(texts.encode()).hexdigest()[:6]


def checklist_version(body: str) -> str:
    """Includes item order, checkbox state and the text between items."""
    lines = body.split("\n")
    span = _span(lines)
    section = "\n".join(lines[span[0] : span[1]]).rstrip("\n") if span else ""
    return hashlib.sha256(section.encode()).hexdigest()[:16]


def check_only(body: str, numbers: Iterable[int], done: bool) -> str:
    wanted = set(numbers)
    for item in checklist_items(body):
        if item.number in wanted:
            body = change_item(body, item, done=done)
    return body


# ---- the editable notes block ---------------------------------------------------------


def _notes_span(body: str) -> tuple[int, int]:
    """The opening prose, or the text under an explicit '## Notas' heading."""
    lines = body.splitlines(keepends=True)
    plain = _outside_fences(lines)
    comment_end = None
    for i, line in enumerate(lines):
        if comment_end:
            plain[i] = False
            if comment_end in line:
                comment_end = None
        elif plain[i] and (start_comment := _COMMENT.search(line)):
            end_marker = "-->" if start_comment.group() == "<!--" else "%%"
            if end_marker not in line[start_comment.end() :]:
                comment_end = end_marker
    start = next(
        (
            i + 1
            for i, line in enumerate(lines)
            if plain[i] and line.strip().casefold() == _NOTES_HEADING
        ),
        0,
    )
    end = next(
        (i for i in range(start, len(lines)) if plain[i] and _NOTES_BOUNDARY.match(lines[i])),
        len(lines),
    )
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return sum(map(len, lines[:start])), sum(map(len, lines[:end]))


def description_of(body: str) -> str:
    start, end = _notes_span(body)
    return body[start:end].strip()


def with_description(body: str, description: str) -> str:
    if description and description_of(description) != description:
        raise TaskError(
            "edite títulos, links soltos e comentários diretamente no arquivo da tarefa"
        )
    start, end = _notes_span(body)
    before, after = body[:start], body[end:]
    if not description:
        return before + after
    if before and not before.endswith("\n"):
        before += "\n"
    separator = "\n\n" if start == end and after and not after.startswith("\n") else "\n"
    return before + description + separator + after
