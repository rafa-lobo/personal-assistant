"""The '## Histórico' section of a task.

One line per change, written to be read by a person. A completion also says what it
changed, which is all that undoing it needs:

    - 2027-01-06 19:02: concluída; próxima em 2027-01-13; status anterior: aberta;
      prazo: 2027-01-06 → 2027-01-13; planejamento concluído: curso123-plano002

(one line in the file). Ending a day's work does the same:

    - 2027-01-05 19:02: trabalhada em 2027-01-05 (curso123-plano001); tempo: 1h30;
      checklist: 3/8; dias acrescentados: curso123-plano-ab12; observação: capítulos 1 a 3

Free text never adds lines and always comes last, after
'observação:', so it can't pass for any of those facts.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from .model import one_line

HISTORY_HEADING = "## Histórico"
NONE = "nenhum"
ARROW = " → "
NOTE = "; observação: "
PREVIOUS_STATUS = "status anterior: "
FINISHED_PLAN = "planejamento concluído: "
CANCELLED_PLANS = "planejamentos cancelados: "
UNCHECKED = "checklist desmarcada: "
WORKED_ON = "trabalhada em "
DAY_UNDONE = "encerramento do dia desfeito"
ADDED_PLANS = "dias acrescentados: "
DROPPED_PLANS = "dias cancelados: "
PLANNED_FOR = "estava planejada para "
PLANS_VERSION = "versão do planejamento: "

# What a completion may change, and how the history calls it.
LABELS = {
    "quando": "lembrete",
    "prazo": "prazo",
    "repetir": "repetição",
    "ultima_conclusao": "última conclusão",
    "aguardando_desde": "aguardando desde",
}
_FIELD_OF = {label: name for name, label in LABELS.items()}
_STAMPED = re.compile(r"(\d{4}-\d\d-\d\d) \d{1,2}:\d\d: (.*)")
_UNCHECKED = re.compile(r"(\d+(?:, \d+)*) \[([0-9a-f]{6})\]")
_WORKED = re.compile(r"(\d{4}-\d\d-\d\d) \(([^)\s]+)\)")
_STATUS_EVENTS = ("concluída", "conclusão desfeita", "cancelada", "retomada", "aguardando;")


def with_reason(text: str, reason: str | None) -> str:
    reason = one_line(reason)
    return f"{text}; motivo: {reason}" if reason else text


def append_history(body: str, stamp: str, text: str) -> str:
    """Append '- stamp: text' at the end of the '## Histórico' section (created if missing)."""
    line = f"- {stamp}: {text}"
    lines = body.split("\n")
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == HISTORY_HEADING)
    except StopIteration:
        trimmed = body.rstrip("\n")
        sep = "\n\n" if trimmed else ""
        return f"{trimmed}{sep}{HISTORY_HEADING}\n{line}\n"
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if re.match(r"^#{1,2} ", lines[i]):
            end = i
            break
    insert_at = end
    while insert_at > start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, line)
    out = "\n".join(lines)
    return out if out.endswith("\n") else out + "\n"


def history_entries(body: str) -> list[str]:
    lines = body.split("\n")
    out, inside = [], False
    for ln in lines:
        if ln.strip() == HISTORY_HEADING:
            inside = True
            continue
        if inside and re.match(r"^#{1,2} ", ln):
            break
        if inside and ln.startswith("- "):
            out.append(ln[2:])
    return out


def history_start(body: str) -> int:
    """Where the history section starts, or -1."""
    pos = 0
    for line in body.split("\n"):
        if line.strip() == HISTORY_HEADING:
            return pos
        pos += len(line) + 1
    return -1


# ---- completions --------------------------------------------------------------


@dataclass
class Completion:
    day: dt.date
    previous: str | None = None  # None: written before the history said it
    changes: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    plan_id: str | None = None
    cancelled_plans: tuple[str, ...] = ()
    unchecked: tuple[int, ...] = ()  # items of the checklist a recurring task starts again
    checklist: str | None = None  # fingerprint of the list they were in


def completion_line(
    previous: str,
    *,
    following: str | None = None,
    ended: bool = False,
    changes: dict[str, tuple[str | None, str | None]] | None = None,
    plan_id: str | None = None,
    cancelled_plans: tuple[str, ...] = (),
    unchecked: Sequence[int] = (),
    checklist: str = "",
    note: str | None = None,
) -> str:
    parts = ["concluída (repetição encerrada)" if ended else "concluída"]
    if following:
        parts.append(f"próxima em {following}")
    parts.append(PREVIOUS_STATUS + previous)
    for name, (old, new) in (changes or {}).items():
        parts.append(f"{LABELS[name]}: {old or NONE}{ARROW}{new or NONE}")
    if plan_id:
        parts.append(FINISHED_PLAN + plan_id)
    if cancelled_plans:
        parts.append(CANCELLED_PLANS + ", ".join(cancelled_plans))
    if unchecked:
        parts.append(f"{UNCHECKED}{', '.join(map(str, unchecked))} [{checklist}]")
    text = "; ".join(parts)
    note = one_line(note)
    return f"{text}{NOTE}{note}" if note else text


def last_completion(body: str) -> Completion | None:
    """The completion that is still the task's latest change of status, if one is."""
    for entry in reversed(history_entries(body)):
        found = _STAMPED.fullmatch(entry.strip())
        if not found or not found.group(2).startswith(_STATUS_EVENTS):
            continue
        if not found.group(2).startswith("concluída"):
            return None
        try:
            out = Completion(dt.date.fromisoformat(found.group(1)))
        except ValueError:  # a stamp edited by hand
            return None
        for part in found.group(2).partition(NOTE)[0].split("; ")[1:]:
            if part.startswith(PREVIOUS_STATUS):
                out.previous = part.removeprefix(PREVIOUS_STATUS)
            elif part.startswith(FINISHED_PLAN):
                out.plan_id = part.removeprefix(FINISHED_PLAN)
            elif part.startswith(CANCELLED_PLANS):
                out.cancelled_plans = tuple(part.removeprefix(CANCELLED_PLANS).split(", "))
            elif part.startswith(UNCHECKED):
                if said := _UNCHECKED.fullmatch(part.removeprefix(UNCHECKED)):
                    out.unchecked = tuple(int(n) for n in said.group(1).split(", "))
                    out.checklist = said.group(2)
            else:
                label, colon, values = part.partition(": ")
                old, arrow, new = values.partition(ARROW)
                if colon and arrow and label in _FIELD_OF:
                    out.changes[_FIELD_OF[label]] = (
                        None if old == NONE else old,
                        None if new == NONE else new,
                    )
        return out
    return None


# ---- a day's work ---------------------------------------------------------------


def minutes_text(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest} min"
    return f"{hours}h{rest:02d}" if rest else f"{hours}h"


@dataclass
class WorkedDay:
    said_on: dt.date
    plan_id: str
    day: dt.date
    planned_for: dt.date | None = None  # the late day it was planned for; None: that day
    unplanned: bool = False
    added: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()
    plans_version: str | None = None


def worked_line(
    day: dt.date,
    plan_id: str,
    *,
    planned_for: dt.date | None,
    minutes: int | None = None,
    progress: str | None = None,
    added: Sequence[str] = (),
    dropped: Sequence[str] = (),
    plans_version: str | None = None,
    note: str | None = None,
) -> str:
    """`planned_for` None: that day wasn't planned."""
    parts = [f"{WORKED_ON}{day.isoformat()} ({plan_id})"]
    if planned_for != day:
        parts.append(PLANNED_FOR + (planned_for.isoformat() if planned_for else NONE))
    if minutes:
        parts.append(f"tempo: {minutes_text(minutes)}")
    if progress:
        parts.append(f"checklist: {progress}")
    if added:
        parts.append(ADDED_PLANS + ", ".join(added))
    if dropped:
        parts.append(DROPPED_PLANS + ", ".join(dropped))
    if plans_version:
        parts.append(PLANS_VERSION + plans_version)
    text = "; ".join(parts)
    note = one_line(note)
    return f"{text}{NOTE}{note}" if note else text


def last_worked_day(body: str) -> WorkedDay | None:
    """The last day's work ended, if nothing ended, reopened or stopped the task since."""
    for entry in reversed(history_entries(body)):
        found = _STAMPED.fullmatch(entry.strip())
        if not found:
            continue
        text = found.group(2)
        if text.startswith((*_STATUS_EVENTS, DAY_UNDONE)):
            return None
        if not text.startswith(WORKED_ON):
            continue
        head, *parts = text.partition(NOTE)[0].split("; ")
        said = _WORKED.fullmatch(head.removeprefix(WORKED_ON))
        if not said:
            return None
        try:
            out = WorkedDay(
                dt.date.fromisoformat(found.group(1)),
                said.group(2),
                dt.date.fromisoformat(said.group(1)),
            )
            for part in parts:
                if part.startswith(PLANNED_FOR):
                    value = part.removeprefix(PLANNED_FOR)
                    out.unplanned = value == NONE
                    out.planned_for = None if out.unplanned else dt.date.fromisoformat(value)
                elif part.startswith(ADDED_PLANS):
                    out.added = tuple(part.removeprefix(ADDED_PLANS).split(", "))
                elif part.startswith(DROPPED_PLANS):
                    out.dropped = tuple(part.removeprefix(DROPPED_PLANS).split(", "))
                elif part.startswith(PLANS_VERSION):
                    out.plans_version = part.removeprefix(PLANS_VERSION)
        except ValueError:  # edited by hand
            return None
        return out
    return None
