"""Check-in use cases: load a form's state and submit answers."""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import Any

from ..storage.base import NotFound
from ..vault.service import Vault
from .daily import (
    COMPLETE,
    apply_checkin,
    daily_path,
    kind_status,
    new_daily,
    prefill,
    read_daily,
)
from .form import Field, build_submission, form_fields, hidden_fields
from .schema import CheckinSchema, SchemaError

EVENING_FROM_HOUR = 16


class CheckinError(ValueError):
    pass


@dataclass
class FormState:
    day: dt.date
    kind: str
    title: str
    fields: list[Field]
    answers: dict[str, Any]
    day_mode: str | None
    workday: bool
    holiday: str | None
    status: str
    path: str


class CheckinService:
    def __init__(self, vault: Vault):
        self.vault = vault
        self.runtime = vault.runtime

    @property
    def schema(self) -> CheckinSchema:
        if self.runtime.schema is None:
            raise CheckinError("schema do check-in indisponível (veja a tela Atenção)")
        return self.runtime.schema

    def now(self) -> dt.datetime:
        return dt.datetime.now(self.runtime.tz)

    def today(self) -> dt.date:
        return self.now().date()

    def default_kind(self, now: dt.datetime | None = None) -> str:
        names = self.schema.kind_names
        now = now or self.now()
        return names[0] if now.hour < EVENING_FROM_HOUR or len(names) == 1 else names[1]

    def path_for(self, day: dt.date) -> str:
        return daily_path(self.runtime.config.folder("checkins"), day)

    def _check_day(self, day: dt.date) -> None:
        if day > self.today():
            raise CheckinError("não é possível preencher check-in de data futura")

    def routine_times(self) -> dict[str, str | None]:
        """Reminder time of each check-in, from the routine tasks (`formulario`)."""
        times: dict[str, str | None] = {name: None for name in self.schema.kind_names}
        rows = self.vault.db.query(
            "SELECT frontmatter FROM files WHERE type = 'tarefa' AND frontmatter IS NOT NULL"
        )
        for row in rows:
            fm = json.loads(row["frontmatter"])
            kind = fm.get("formulario")
            if kind in times and fm.get("lembrar"):
                times[kind] = str(fm["lembrar"])
        return times

    def load(self, day: dt.date, kind: str) -> FormState:
        schema = self.schema
        k = schema.kind(kind)
        path = self.path_for(day)
        try:
            text, _ = self.vault.read_text(path)
            data = read_daily(text)
        except NotFound:
            data = {}
        workday = self.runtime.holidays.is_workday(day)
        answers = prefill(schema, kind, data)
        day_mode = data.get(schema.mode_key)
        mode_in_kind = schema.mode_key in k.field_names
        if mode_in_kind and schema.mode_key not in answers:
            answers[schema.mode_key] = schema.default_mode(workday)
        fields = form_fields(schema, kind, mode_known=day_mode is not None)
        return FormState(
            day=day,
            kind=kind,
            title=k.title,
            fields=fields,
            answers=answers,
            day_mode=day_mode,
            workday=workday,
            holiday=self.runtime.holidays.name(day),
            status=kind_status(schema, kind, data) if data else "aguardando",
            path=path,
        )

    def submit(self, day: dt.date, kind: str, answers: dict[str, Any], actor: str) -> str:
        schema = self.schema
        try:
            schema.kind(kind)
        except SchemaError as exc:
            raise CheckinError(str(exc)) from None
        self._check_day(day)
        path = self.path_for(day)
        workday = self.runtime.holidays.is_workday(day)

        def create() -> str:
            return new_daily(schema, day, workday, self.routine_times())

        def transform(text: str) -> str:
            data = read_daily(text)
            # The kind that owns the mode field always sets it; others read it from the file.
            owns_mode = schema.mode_key in schema.kind(kind).field_names
            day_mode = None if owns_mode else data.get(schema.mode_key)
            sub = build_submission(schema, kind, answers, day_mode)
            stale = hidden_fields(schema, kind, sub, mode_known=day_mode is not None)
            return apply_checkin(schema, text, kind, sub, stale)

        # Validate before touching the file, so bad input never creates a file.
        try:
            existing, _ = self.vault.read_text(path)
            transform(existing)
        except NotFound:
            transform(create())

        meta = self.vault.update_text(
            path,
            transform,
            actor=actor,
            action="checkin",
            summary=f"{kind} {day.isoformat()}",
            create=create,
        )
        return meta.path

    def is_complete(self, day: dt.date, kind: str) -> bool:
        row = self.vault.db.query_one(
            "SELECT statuses FROM checkins WHERE date = ?", (day.isoformat(),)
        )
        return bool(row) and json.loads(row["statuses"]).get(kind) == COMPLETE
