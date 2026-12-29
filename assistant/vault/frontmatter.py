"""Frontmatter parsing and line-level editing.

Vault files are edited by hand (Obsidian) and by other tools, so they contain
comments, blank lines, quoted and unquoted scalars and nested blocks. Re-dumping
the whole YAML would change bytes the user never touched. Instead, edits work on
the raw lines: only the lines of the keys being set or removed change; every
other byte of the file is preserved.

Parsing uses ruamel.yaml (YAML 1.2, so "09:00" stays a string and "não" is not a
boolean).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
from dataclasses import dataclass, field
from io import StringIO
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.constructor import SafeConstructor
from ruamel.yaml.error import YAMLError

_parsers = threading.local()


class _ImpossibleDatesAsText(SafeConstructor):
    def construct_yaml_timestamp(self, node, values=None):
        try:
            return super().construct_yaml_timestamp(node, values)
        except ValueError:  # 2027-02-30
            return node.value


_ImpossibleDatesAsText.add_constructor(
    "tag:yaml.org,2002:timestamp", _ImpossibleDatesAsText.construct_yaml_timestamp
)


def _parser(impossible_dates: bool = False) -> YAML:
    """A YAML instance keeps the state of the document it is reading: one per thread."""
    name = "lenient" if impossible_dates else "safe"
    yaml = getattr(_parsers, name, None)
    if yaml is None:
        yaml = YAML(typ="safe", pure=True)
        if impossible_dates:
            yaml.Constructor = _ImpossibleDatesAsText
        # Hand-edited files sometimes repeat a key. Read them anyway (the first value
        # wins, as in ruamel); the indexer reports duplicates as problems and writes
        # collapse them.
        yaml.allow_duplicate_keys = True
        setattr(_parsers, name, yaml)
    return yaml


_BLOCK_SCALAR = re.compile(r"^(?:[&!]\S*\s+)*[|>]")
_KEY_LINE = re.compile(r"^(?![\s#-])([^:\n]+?):(?:[ \t]|$)")


class FrontmatterError(ValueError):
    """The frontmatter block exists but is not valid YAML (or not a mapping)."""


def normalize_newlines(text: str) -> str:
    if text.startswith("﻿"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n")


def parse_yaml(source: str, *, impossible_dates: bool = False) -> Any:
    """`impossible_dates`: a date that doesn't exist is kept as text instead of refused."""
    try:
        return _parser(impossible_dates).load(StringIO(source))
    except YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" (linha {mark.line + 1})" if mark is not None else ""
        raise FrontmatterError(f"YAML inválido no frontmatter{where}") from None
    except ValueError:  # ruamel builds dates as it reads, and 2027-02-30 isn't one
        raise FrontmatterError(
            "valor inválido no frontmatter, como uma data que não existe"
        ) from None


@dataclass
class Document:
    """A markdown file split into frontmatter lines and body.

    `lines` excludes the two `---` delimiters. `has_frontmatter` is False for a
    file without a frontmatter block (adding a key creates one).
    """

    lines: list[str] = field(default_factory=list)
    body: str = ""
    has_frontmatter: bool = False
    closing: str = "---\n"  # the closing delimiter line as found (may lack \n at EOF)
    keeps_impossible_dates = False  # not a field: see tasks/document.py

    @classmethod
    def parse(cls, text: str) -> Document:
        text = normalize_newlines(text)
        if not text.startswith("---\n"):
            return cls(body=text)
        rest = text[4:]
        # The closing delimiter is the first line that is exactly '---'.
        pos = 0
        lines: list[str] = []
        while True:
            nl = rest.find("\n", pos)
            line = rest[pos:] if nl == -1 else rest[pos:nl]
            if line == "---":
                closing = "---\n" if nl != -1 else "---"
                body = "" if nl == -1 else rest[nl + 1 :]
                return cls(lines=lines, body=body, has_frontmatter=True, closing=closing)
            if nl == -1:
                # No closing delimiter: not a frontmatter block.
                return cls(body=text)
            lines.append(line)
            pos = nl + 1

    def render(self) -> str:
        if not self.has_frontmatter:
            return self.body
        inner = "".join(line + "\n" for line in self.lines)
        return "---\n" + inner + self.closing + self.body

    # ---- reading -------------------------------------------------------

    def data(self) -> dict[str, Any]:
        """Parsed frontmatter. Raises FrontmatterError when the YAML is broken."""
        if not self.has_frontmatter or not any(line.strip() for line in self.lines):
            return {}
        value = parse_yaml("\n".join(self.lines), impossible_dates=self.keeps_impossible_dates)
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise FrontmatterError("o frontmatter não é um mapa de chaves")
        return {str(k): v for k, v in value.items()}

    def keys(self) -> list[str]:
        seen: dict[str, None] = {}
        for k, _, _ in self._spans():
            seen.setdefault(k)
        return list(seen)

    def duplicate_keys(self) -> list[str]:
        counts: dict[str, int] = {}
        for k, _, _ in self._spans():
            counts[k] = counts.get(k, 0) + 1
        return [k for k, c in counts.items() if c > 1]

    def _spans(self) -> list[tuple[str, int, int]]:
        """(key, first line index, end index exclusive) for each top-level key.

        A key owns its own line plus the indented and list lines after it, also past
        blank lines and comments when its value goes on below them. Comments and blank
        lines between keys belong to nobody.
        """
        spans: list[tuple[str, int, int]] = []
        i, n = 0, len(self.lines)
        while i < n:
            m = _KEY_LINE.match(self.lines[i])
            if not m:
                i += 1
                continue
            key = m.group(1).strip().strip("'\"")
            block_text = bool(_BLOCK_SCALAR.match(self.lines[i][m.end() :].strip()))
            end = i + 1
            for at in range(i + 1, n):
                line = self.lines[at]
                text = line.strip()
                if not text:
                    continue
                if line[0] in " \t-":
                    # A comment after a gap is between keys, unless it is a block's text.
                    if at == end or block_text or not text.startswith("#"):
                        end = at + 1
                elif not text.startswith("#"):
                    break
            spans.append((key, i, end))
            i = end
        return spans

    # ---- editing -------------------------------------------------------

    def set(
        self,
        key: str,
        value: Any,
        *,
        after: list[str] | tuple[str, ...] = (),
        before: list[str] | tuple[str, ...] = (),
        current: dict[str, Any] | None = None,
    ) -> bool:
        """Set a top-level scalar key. Returns True if the file changed.

        An existing key keeps its position; its line is only rewritten when the
        value actually differs (so quoting style of unchanged values survives).
        A new key goes right after the last existing key listed in `after`,
        else right before the first existing key in `before`, else at the end.
        """
        self.has_frontmatter = True
        all_spans = self._spans()
        spans: dict[str, tuple[int, int]] = {}
        for k, s, e in all_spans:
            spans.setdefault(k, (s, e))
        line = format_line(key, value)
        if key in spans:
            dupes = [(s, e) for k, s, e in all_spans if k == key][1:]
            if current is None:
                current = self.data()
            if not dupes and key in current and values_equal(current[key], value):
                return False
            for s, e in reversed(dupes):  # collapse repeated keys into the first one
                del self.lines[s:e]
            s, e = spans[key]
            self.lines[s:e] = [line]
            return True
        anchors_after = [spans[k][1] for k in after if k in spans]
        anchors_before = [spans[k][0] for k in before if k in spans]
        if anchors_after:
            pos = max(anchors_after)
        elif anchors_before:
            pos = min(anchors_before)
        else:
            pos = len(self.lines)
            while pos > 0 and not self.lines[pos - 1].strip():
                pos -= 1  # keep trailing blank lines after the new key
        self.lines.insert(pos, line)
        return True

    def delete(self, key: str) -> bool:
        found = [(s, e) for k, s, e in self._spans() if k == key]
        for s, e in reversed(found):
            del self.lines[s:e]
        return bool(found)


def values_equal(a: Any, b: Any) -> bool:
    return _canon(a) == _canon(b)


def _canon(v: Any) -> Any:
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, int | float):
        return v
    return str(v)


# ---- scalar formatting -------------------------------------------------

# Plain strings that YAML 1.1 parsers (and some tools) would read as non-strings.
_YAML11_SPECIAL = re.compile(
    r"^(y|yes|n|no|true|false|on|off|null|~|[-+]?(\d[\d_]*)?\.?\d+([eE][-+]?\d+)?"
    r"|[-+]?0[xob][0-9a-f_]+|\d+(:\d+)+(\.\d*)?|\.inf|\.nan)$",
    re.IGNORECASE,
)
_PLAIN_SAFE = re.compile(r"^[^\s\-?:,\[\]{}#&*!|>'\"%@`][^\n]*$")


def format_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, dt.date):
        return value.isoformat()
    if not isinstance(value, str):
        raise TypeError(f"valor não suportado no frontmatter: {type(value).__name__}")
    s = value
    needs_quotes = (
        s == ""
        or s != s.strip()
        or "\n" in s
        or ": " in s
        or " #" in s
        or s.endswith(":")
        or not _PLAIN_SAFE.match(s)
        or _YAML11_SPECIAL.match(s) is not None
        or _looks_like_date(s)
    )
    if not needs_quotes:
        try:
            needs_quotes = parse_yaml(s) != s
        except FrontmatterError:
            needs_quotes = True
    return json.dumps(s, ensure_ascii=False) if needs_quotes else s


def _looks_like_date(s: str) -> bool:
    return re.match(r"^\d{4}-\d{1,2}-\d{1,2}([ tT].*)?$", s) is not None


def format_line(key: str, value: Any) -> str:
    return f"{key}: {format_scalar(value)}"


def to_jsonable(value: Any) -> Any:
    """Convert parsed YAML (dates, nested structures) into JSON-safe values."""
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [to_jsonable(v) for v in value]
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, bytes | set):  # !!binary, !!set: one such note mustn't stop the sync
        return str(value)
    return value


# A properties block that is clearly intended but does not count as frontmatter
# (Obsidian ignores it too): something before the opening line (spaces, a blank
# line, stray text), or no closing line.
_MISPLACED = re.compile(
    r"\A(?:[^\n]*\n){0,3}?[ \t]*---[ \t]*\n(?:[ \t]*[\w-]+:[^\n]*\n)+[ \t]*---[ \t]*$", re.M
)
_OPEN_ONLY = re.compile(r"\A---[ \t]*\n(?:[\w-]+:[^\n]*\n)+")


def frontmatter_hint(text: str) -> str | None:
    """Why an apparent properties block was ignored, or None. Expects LF text."""
    if text.startswith("---\n") or text.startswith("--- \n"):
        if not Document.parse(text).has_frontmatter and _OPEN_ONLY.match(text):
            return "frontmatter sem o --- de fechamento: as propriedades foram ignoradas"
        return None
    if _MISPLACED.match(text):
        return "frontmatter ignorado: o --- de abertura deve ser a primeira linha, sem nada antes"
    return None
