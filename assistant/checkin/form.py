"""Check-in answers: visibility rules, validation and the values to write."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .schema import BINARY, CheckinSchema, Field, normalize_drops


class AnswerError(ValueError):
    def __init__(self, errors: dict[str, str]):
        self.errors = errors
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))


def form_fields(schema: CheckinSchema, kind: str, mode_known: bool) -> list[Field]:
    """Fields shown for a check-in. A kind without the mode field gets it on top
    when the day's mode is still unknown (e.g. evening filled before morning)."""
    fields = list(schema.kind(kind).fields)
    mode_field = schema.mode_field()
    if not mode_known and mode_field and mode_field not in fields:
        fields.insert(0, mode_field)
    return fields


def is_visible(f: Field, answers: dict[str, Any], by_name: dict[str, Field]) -> bool:
    if not f.condition:
        return True
    dep = f.condition["campo"]
    if dep in by_name and not is_visible(by_name[dep], answers, by_name):
        return False
    value = answers.get(dep)
    allowed = [str(v) for v in f.condition["em"]]
    return value is not None and str(value) in allowed


@dataclass
class Submission:
    values: dict[str, Any] = field(default_factory=dict)  # keys to write, in schema order
    unanswered: list[str] = field(default_factory=list)


def clean_value(f: Field, raw: Any) -> Any:
    """Validate one answer. Returns the value to store (None = not answered)."""
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return None
    if f.type == "pick":
        value = str(raw)
        if value not in f.option_values():
            raise ValueError(f"esperado um de {', '.join(f.option_values())}")
        return value
    if f.type == "escala1a5":
        try:
            n = int(raw)
        except (TypeError, ValueError):
            n = 0
        if not 1 <= n <= 5 or (isinstance(raw, float) and raw != n):
            raise ValueError("esperado um número de 1 a 5")
        return n
    if f.type == "binario":
        value = str(raw).strip().lower()
        if value in ("true", "nao"):
            value = {"true": "sim", "nao": "não"}[value]
        if value == "false":
            value = "não"
        if value not in BINARY:
            raise ValueError("esperado 'sim' ou 'não'")
        return value
    if f.type == "gotas":
        value = normalize_drops(raw)
        if value is None:
            raise ValueError("esperado '<n>gts' ou 'não'")
        if value != "não":
            n = int(value[:-3])
            lo, hi = f.drop_range
            if not lo <= n <= hi:
                raise ValueError(f"esperado entre {lo} e {hi} gotas")
        return value
    if f.type == "texto":
        return str(raw).strip()
    raise ValueError(f"tipo desconhecido: {f.type}")


def build_submission(
    schema: CheckinSchema,
    kind: str,
    answers: dict[str, Any],
    day_mode: str | None,
) -> Submission:
    """Validate answers for a check-in and compute the keys to write.

    - visible fields are written (unanswered -> null);
    - hidden fields with `senao` are written with that value;
    - hidden fields without `senao` are not written (the caller nulls them if a
      stale value exists in the file).
    """
    mode_known = day_mode is not None
    fields = form_fields(schema, kind, mode_known)
    by_name = {f.name: f for f in fields}
    errors: dict[str, str] = {}
    cleaned: dict[str, Any] = {}
    for f in fields:
        try:
            cleaned[f.name] = clean_value(f, answers.get(f.name))
        except ValueError as exc:
            errors[f.name] = str(exc)
    unknown = set(answers) - set(by_name)
    for name in sorted(unknown):
        errors[name] = "campo desconhecido neste check-in"
    if errors:
        raise AnswerError(errors)

    context = dict(cleaned)
    if mode_known and schema.mode_key not in by_name:
        context[schema.mode_key] = day_mode

    sub = Submission()
    for f in fields:
        if is_visible(f, context, by_name):
            sub.values[f.name] = cleaned[f.name]
            if cleaned[f.name] is None and not f.skippable:
                sub.unanswered.append(f.name)
        elif f.has_else:
            sub.values[f.name] = f.else_value
    return sub


def hidden_fields(schema: CheckinSchema, kind: str, sub: Submission, mode_known: bool) -> list[str]:
    """Fields of the kind that were not written (hidden, no `senao`)."""
    return [f.name for f in form_fields(schema, kind, mode_known) if f.name not in sub.values]
