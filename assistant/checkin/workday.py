"""Working days: Monday to Friday, except the dates listed in the holidays file.

The holidays file (`_sistema/feriados.md`) has frontmatter lists named
`feriados_AAAA` and `pessoais_AAAA`. Items are either dates or mappings with a
`data` key.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

_LIST_KEY = re.compile(r"^(feriados|pessoais)_\d{4}$")


class Holidays:
    def __init__(self, dates: dict[dt.date, str] | None = None, public: set[dt.date] | None = None):
        self.dates = dates or {}
        # `feriados_AAAA` only: a personal day off doesn't close banks.
        self.public = set(self.dates) if public is None else public

    @classmethod
    def from_frontmatter(cls, data: dict[str, Any]) -> Holidays:
        dates: dict[dt.date, str] = {}
        public: set[dt.date] = set()
        for key, items in data.items():
            if not _LIST_KEY.match(str(key)) or not isinstance(items, list):
                continue
            for item in items:
                name = ""
                if isinstance(item, dict):
                    name = str(item.get("nome") or "")
                    item = item.get("data")
                day = _to_date(item)
                if day:
                    dates[day] = name
                    if str(key).startswith("feriados"):
                        public.add(day)
        return cls(dates, public)

    def is_workday(self, day: dt.date) -> bool:
        return day.weekday() < 5 and day not in self.dates

    def next_business_day(self, day: dt.date) -> dt.date:
        """`day`, or the first day after it when banks open."""
        while day.weekday() >= 5 or day in self.public:
            day += dt.timedelta(days=1)
        return day

    def name(self, day: dt.date) -> str | None:
        return self.dates.get(day)


def _to_date(value: Any) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None
