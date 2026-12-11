"""Daily check-in files: path, creation and merging a submitted check-in.

The file format is the user's history: only the keys of the submitted check-in
change, existing key order is kept, unknown and preserved keys are untouched,
and new keys go at the end of their check-in's block.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from ..vault.frontmatter import Document
from .form import Submission
from .schema import CheckinSchema, normalize_drops

PENDING = "aguardando"
COMPLETE = "completo"
_PENDING_ALIASES = {"aguardando", "pendente"}


def daily_path(template: str, day: dt.date) -> str:
    return template.format(ano=f"{day.year:04d}", data=day.isoformat())


def daily_path_regex(template: str) -> re.Pattern[str]:
    """Regex matching daily paths; group 'data' holds the ISO date."""
    parts = re.split(r"(\{ano\}|\{data\})", template)
    out = []
    for p in parts:
        if p == "{ano}":
            out.append(r"\d{4}")
        elif p == "{data}":
            out.append(r"(?P<data>\d{4}-\d{2}-\d{2})")
        else:
            out.append(re.escape(p))
    return re.compile("^" + "".join(out) + "$")


def normalize_status(value: Any) -> str:
    s = str(value or "").strip().lower()
    if s == COMPLETE:
        return COMPLETE
    return PENDING if s in _PENDING_ALIASES or not s else s


def new_daily(
    schema: CheckinSchema,
    day: dt.date,
    workday: bool,
    times: dict[str, str | None],
) -> str:
    """A daily file with metadata only: date, mode, workday and per-kind time/status."""
    doc = Document(has_frontmatter=True)
    doc.set(schema.date_key, day)
    doc.set(schema.mode_key, schema.default_mode(workday))
    doc.set(schema.workday_key, workday)
    for k in schema.kinds.values():
        if k.time_key:
            doc.set(k.time_key, times.get(k.name))
        if k.status_key:
            doc.set(k.status_key, PENDING)
    return doc.render()


def read_daily(text: str) -> dict[str, Any]:
    return Document.parse(text).data()


def kind_status(schema: CheckinSchema, kind: str, data: dict[str, Any]) -> str:
    key = schema.kind(kind).status_key
    return normalize_status(data.get(key)) if key else PENDING


def prefill(schema: CheckinSchema, kind: str, data: dict[str, Any]) -> dict[str, Any]:
    """Current answers of a kind, as the form expects them."""
    out: dict[str, Any] = {}
    for f in schema.kind(kind).fields:
        if f.name not in data:
            continue
        v = data[f.name]
        if f.type == "gotas":
            v = normalize_drops(v)
        elif f.type == "binario" and isinstance(v, bool):
            v = "sim" if v else "não"
        out[f.name] = v
    mode_field = schema.mode_field()
    if mode_field and schema.mode_key in data:
        out[schema.mode_key] = data[schema.mode_key]
    return out


def apply_checkin(
    schema: CheckinSchema,
    text: str,
    kind: str,
    sub: Submission,
    stale: list[str] = (),
) -> str:
    """Merge a submission into a daily file's text and mark the kind complete.

    `stale` lists fields no longer applicable (hidden by the answers): if the
    file has a value for them it becomes null; absent ones are not added.
    """
    doc = Document.parse(text)
    current = doc.data()
    k = schema.kind(kind)
    # Anchors for new keys: the fields of each check-in, minus the metadata keys
    # that every daily file has at the top (e.g. the mode).
    own = [n for n in k.field_names if n not in schema.always_keys]
    others = [
        n
        for name, ok in schema.kinds.items()
        if name != kind
        for n in ok.field_names
        if n not in schema.always_keys
    ]
    meta_keys = list(schema.always_keys)
    for ok in schema.kinds.values():
        meta_keys += [x for x in (ok.time_key, ok.status_key) if x]

    for key, value in sub.values.items():
        if key in schema.always_keys:
            idx = schema.always_keys.index(key)
            doc.set(key, value, after=schema.always_keys[:idx], current=current)
        else:
            doc.set(key, value, after=own, before=others, current=current)
    for key in stale:
        if key in current and current[key] is not None:
            doc.set(key, None, current=current)
    if k.status_key:
        doc.set(k.status_key, COMPLETE, after=meta_keys, current=current)
    return doc.render()
