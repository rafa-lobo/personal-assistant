"""The '## Histórico' section of a task.

One line per change, written to be read by a person. A completion also says what it
changed, which is all that undoing it needs:

    - 2027-01-06 19:02: concluída; próxima em 2027-01-13; status anterior: aberta;
      prazo: 2027-01-06 → 2027-01-13; planejamento concluído: curso123-plano002

(one line in the file). Free text never adds lines and always comes last, after
'observação:', so it can't pass for any of those facts.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

HISTORY_HEADING = "## Histórico"
NONE = "nenhum"
ARROW = " → "
NOTE = "; observação: "
PREVIOUS_STATUS = "status anterior: "
FINISHED_PLAN = "planejamento concluído: "
CANCELLED_PLANS = "planejamentos cancelados: "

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
_STATUS_EVENTS = ("concluída", "conclusão desfeita", "cancelada", "retomada", "aguardando;")


def one_line(text: object) -> str:
    """Free text as one history line: it can neither add entries nor open a section."""
    return " ".join(str(text or "").split())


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


def description_of(body: str) -> str:
    idx = history_start(body)
    return (body[:idx] if idx >= 0 else body).strip()


# ---- completions --------------------------------------------------------------


@dataclass
class Completion:
    day: dt.date
    previous: str | None = None  # None: written before the history said it
    changes: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    plan_id: str | None = None
    cancelled_plans: tuple[str, ...] = ()


def completion_line(
    previous: str,
    *,
    following: str | None = None,
    ended: bool = False,
    changes: dict[str, tuple[str | None, str | None]] | None = None,
    plan_id: str | None = None,
    cancelled_plans: tuple[str, ...] = (),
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
