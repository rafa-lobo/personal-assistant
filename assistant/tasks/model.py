"""The `tarefa` type: parsing and validation of a task file's frontmatter.

Field names and values stay in Portuguese because they are vault data.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import secrets
import string
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dateutil.rrule import rrulestr
from jsonschema import Draft202012Validator

from .durations import Duration, DurationError
from .planning import DEFAULT_CATEGORY, PLANNED, PLANNING_FIELDS, Plan, parse_day, read_planning

DEFAULT_SCHEMA = json.loads((Path(__file__).parent / "tarefa.schema.json").read_text("utf-8"))
OPEN, WAITING, DONE, CANCELLED = "aberta", "aguardando", "feita", "cancelada"
ONCE, RECURRING = "unica", "recorrente"
FIELD_ORDER = [
    "tipo",
    "id",
    "titulo",
    "status",
    "modo",
    "categoria",
    "prazo",
    "planejamentos",
    "quando",
    "lembrar",
    "repetir",
    "intervalo_apos_conclusao",
    "insistir",
    "insistir_max",
    "aguardando_desde",
    "aguardando_por",
    "cobrar_em",
    "ultima_conclusao",
    "area",
    "projeto",
    "espaco",
    "formulario",
    "ignorar_silencio",
    "criada_em",
    "criada_por",
]
DATE_FIELDS = ("prazo", "quando", "aguardando_desde", "cobrar_em", "ultima_conclusao")
NAG_MAX = 1_000_000
NO = ("não", "nao", False)
NO_FOLLOW_UP = "não"  # in `cobrar_em`. Absent is different: the config's default
_ID_ALPHABET = string.ascii_lowercase + string.digits
_INTERVAL = re.compile(r"INTERVAL\s*=\s*([+-]?\d+)", re.IGNORECASE)
_DATETIME = re.compile(r"^(\d{4}-\d{2}-\d{2})(?: (\d{1,2}):(\d{2}))?$")


class TaskError(ValueError):
    """An expected failure, said in words for the person or AI that asked."""


def one_line(text: object) -> str:
    """Free text as one line: in a history it can neither add entries nor open a section."""
    return " ".join(str(text or "").split())


def preceding(key: str) -> list[str]:
    """The keys a new one is written after."""
    if key in FIELD_ORDER:
        return FIELD_ORDER[: FIELD_ORDER.index(key)]
    return FIELD_ORDER


def new_id() -> str:
    return "".join(secrets.choice(_ID_ALPHABET) for _ in range(8))


def parse_when(value: Any) -> dt.date | dt.datetime | None:
    """'AAAA-MM-DD' -> date, 'AAAA-MM-DD HH:MM' -> naive datetime (vault timezone)."""
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value.replace(tzinfo=None, second=0, microsecond=0)
    if isinstance(value, dt.date):
        return value
    m = _DATETIME.match(str(value).strip())
    if not m:
        raise ValueError(f"data inválida: {value!r} (use AAAA-MM-DD ou AAAA-MM-DD HH:MM)")
    day = dt.date.fromisoformat(m.group(1))
    if m.group(2) is None:
        return day
    return dt.datetime.combine(day, dt.time(int(m.group(2)), int(m.group(3))))


def parse_time(value: Any) -> dt.time | None:
    if value is None or value == "":
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(value).strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError(f"hora inválida: {value!r} (use HH:MM)")
    return dt.time(int(m.group(1)), int(m.group(2)))


def format_when(value: dt.date | dt.datetime | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    return value.isoformat()


def yaml_when(value: dt.date | dt.datetime | str | None):
    """Value to write for a date field: plain YAML date when there is no time,
    'AAAA-MM-DD HH:MM' text otherwise (matches hand-written vault files)."""
    if isinstance(value, str):
        try:
            value = parse_when(value)
        except ValueError:
            return value
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    return value


def parse_follow_up(value: Any) -> Duration | dt.date | None:
    """`cobrar_em`: a day, a duration counted from `aguardando_desde`, or 'não' (None)."""
    if value in NO:
        return None
    if isinstance(value, dt.date) or re.match(r"^\d{4}-", str(value)):
        return parse_day(value, "campo 'cobrar_em'")
    return Duration.parse(value)


def as_date(value: dt.date | dt.datetime) -> dt.date:
    return value.date() if isinstance(value, dt.datetime) else value


def parse_rrule(rule: str, dtstart: dt.datetime):
    text = rule.strip()
    if not text.upper().startswith("RRULE:"):
        text = "RRULE:" + text
    if any(int(n) < 1 for n in _INTERVAL.findall(text)):
        # dateutil would look for the next date forever
        raise ValueError(f"regra de repetição inválida: {rule!r} (INTERVAL deve ser 1 ou mais)")
    try:
        return rrulestr(text, dtstart=dtstart)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"regra de repetição inválida: {rule!r} ({exc})") from None


@dataclass
class Task:
    path: str
    id: str | None
    title: str
    status: str
    mode: str
    when: dt.date | dt.datetime | None = None
    remind: dt.time | None = None
    repeat: str | None = None
    interval: Duration | None = None
    nag: Duration | None = None
    nag_off: bool = False
    nag_max: int | None = None
    waiting_since: dt.date | dt.datetime | None = None
    waiting_for: str | None = None
    follow_up: Duration | dt.date | None = None  # None: the config's default
    follow_up_off: bool = False
    last_done: dt.date | dt.datetime | None = None
    area: str | None = None
    project: str | None = None
    form: str | None = None
    ignore_silence: bool = False
    created_at: str | None = None
    created_by: str | None = None
    category: str = DEFAULT_CATEGORY
    deadline: dt.date | None = None
    plans: tuple[Plan, ...] = ()
    # Planning fields that can't be read. The task still exists and still reminds.
    field_errors: dict[str, list[str]] = field(default_factory=dict)

    @property
    def planned(self) -> list[Plan]:
        """The active plans, earliest first."""
        return sorted((p for p in self.plans if p.status == PLANNED), key=lambda p: p.day)

    @property
    def recurring(self) -> bool:
        return self.mode == RECURRING

    @property
    def is_routine(self) -> bool:
        return bool(self.form)

    @property
    def active(self) -> bool:
        return self.status in (OPEN, WAITING)


# ---- validation ----------------------------------------------------------


def _schema_message(err) -> str:
    where = ".".join(str(p) for p in err.absolute_path) or None
    v = err.validator
    if v == "required":
        missing = err.message.split("'")[1] if "'" in err.message else err.message
        return f"campo obrigatório ausente: '{missing}'"
    label = f"campo '{where}'" if where else "frontmatter"
    if v == "enum":
        opts = ", ".join("null" if o is None else str(o) for o in err.validator_value)
        return f"{label}: valor {err.instance!r} inválido; esperado um de: {opts}"
    if v == "const":
        return f"{label}: esperado {err.validator_value!r}"
    if v == "pattern":
        hint = {
            "quando": "AAAA-MM-DD ou AAAA-MM-DD HH:MM",
            "aguardando_desde": "AAAA-MM-DD",
            "ultima_conclusao": "AAAA-MM-DD",
            "lembrar": "HH:MM",
            "id": "8 caracteres [a-z0-9]",
            "prazo": "AAAA-MM-DD",
        }.get(where or "", err.validator_value)
        return f"{label}: valor {err.instance!r} fora do formato ({hint})"
    if v == "type":
        found = type(err.instance).__name__
        return f"{label}: tipo inválido ({found}); esperado {err.validator_value}"
    if v in ("minimum", "minLength"):
        return f"{label}: valor {err.instance!r} abaixo do mínimo"
    return f"{label}: {err.message}"


class TaskValidator:
    def __init__(self, schema: dict | None = None):
        self.schema = schema or DEFAULT_SCHEMA
        Draft202012Validator.check_schema(self.schema)
        self._validator = Draft202012Validator(self.schema)

    def validate(self, path: str, fm: dict[str, Any]) -> tuple[Task | None, list[str]]:
        """Validate JSON-safe frontmatter (dates as text). Returns (task, errors).

        Errors in the planning fields don't undo the task: they are in `task.field_errors`.
        """
        errors: list[str] = []
        planning = read_planning(fm)
        from_schema: dict[str, list[str]] = {}
        for err in sorted(self._validator.iter_errors(fm), key=lambda e: list(map(str, e.path))):
            top = err.absolute_path[0] if err.absolute_path else None
            if top in PLANNING_FIELDS:
                from_schema.setdefault(top, []).append(_schema_message(err))
            else:
                errors.append(_schema_message(err))
        # A vault's schema may be stricter; where both object, the code says it better.
        field_errors = {**from_schema, **planning.errors}
        if errors:
            return None, errors
        if not fm["titulo"].strip():
            return None, ["informe o título da tarefa"]
        task = Task(
            path=path,
            id=fm.get("id"),
            title=str(fm["titulo"]).strip(),
            status=fm["status"],
            mode=fm["modo"],
            area=fm.get("area"),
            project=fm.get("projeto"),
            form=fm.get("formulario") or None,
            ignore_silence=fm.get("ignorar_silencio") in ("sim", True),
            created_at=fm.get("criada_em"),
            created_by=fm.get("criada_por"),
            nag_max=fm.get("insistir_max"),
            waiting_for=one_line(fm.get("aguardando_por")) or None,
            category=planning.category,
            deadline=planning.deadline,
            plans=planning.plans,
            field_errors=field_errors,
        )

        def guard(fn):
            try:
                fn()
            except (ValueError, DurationError) as exc:
                errors.append(str(exc))

        def set_dates():
            task.when = parse_when(fm.get("quando"))
            task.remind = parse_time(fm.get("lembrar"))
            task.waiting_since = parse_when(fm.get("aguardando_desde"))
            task.last_done = parse_when(fm.get("ultima_conclusao"))

        guard(set_dates)
        if fm.get("intervalo_apos_conclusao"):
            guard(lambda: setattr(task, "interval", Duration.parse(fm["intervalo_apos_conclusao"])))
        if fm.get("cobrar_em"):
            guard(lambda: setattr(task, "follow_up", parse_follow_up(fm["cobrar_em"])))
            task.follow_up_off = fm["cobrar_em"] in NO
        nag = fm.get("insistir")
        if nag in NO:
            task.nag_off = True
        elif nag:
            guard(lambda: setattr(task, "nag", Duration.parse(nag)))
        if fm.get("repetir"):
            task.repeat = str(fm["repetir"]).strip()
            guard(lambda: parse_rrule(task.repeat, dt.datetime(2000, 1, 1)))

        if isinstance(task.nag_max, int) and task.nag_max > NAG_MAX:
            errors.append(f"campo 'insistir_max': valor grande demais (no máximo {NAG_MAX})")
        has_repeat, has_interval = bool(fm.get("repetir")), bool(fm.get("intervalo_apos_conclusao"))
        if task.mode == RECURRING and has_repeat == has_interval:
            errors.append(
                "tarefa recorrente exige exatamente um entre 'repetir' e 'intervalo_apos_conclusao'"
            )
        if task.mode == ONCE and (has_repeat or has_interval):
            errors.append("tarefa única não pode ter 'repetir' nem 'intervalo_apos_conclusao'")
        if task.status == WAITING and not fm.get("aguardando_desde"):
            errors.append("tarefa 'aguardando' exige 'aguardando_desde'")
        return (None, errors) if errors else (task, [])
