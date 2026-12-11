"""Task create/edit form: simple repetition options <-> RRULE, area choices."""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from typing import Any

from ..tasks.durations import Duration, DurationError
from ..tasks.service import parse_link

WEEKDAYS = [
    ("MO", "seg"),
    ("TU", "ter"),
    ("WE", "qua"),
    ("TH", "qui"),
    ("FR", "sex"),
    ("SA", "sáb"),
    ("SU", "dom"),
]
WEEKDAY_NAMES = {
    "MO": "segunda",
    "TU": "terça",
    "WE": "quarta",
    "TH": "quinta",
    "FR": "sexta",
    "SA": "sábado",
    "SU": "domingo",
}
REPEAT_KINDS = [
    ("nenhuma", "Não repete"),
    ("diaria", "Todo dia"),
    ("semanal", "Dias da semana"),
    ("mensal_dia", "Todo mês, no dia"),
    ("mensal_ultimo", "Todo mês, no último…"),
    ("intervalo", "Um tempo depois de concluir"),
    ("personalizada", "Regra personalizada (RRULE)"),
]
NAG_CHOICES = [
    ("", "Padrão"),
    ("não", "Não insistir"),
    ("30 minutos", "A cada 30 minutos"),
    ("1 hora", "A cada 1 hora"),
    ("2 horas", "A cada 2 horas"),
    ("3 horas", "A cada 3 horas"),
]
INTERVAL_UNITS = [("dias", "dias"), ("semanas", "semanas"), ("meses", "meses"), ("anos", "anos")]


class FormError(ValueError):
    def __init__(self, errors: dict[str, str]):
        self.errors = errors
        super().__init__("; ".join(errors.values()))


@dataclass
class TaskForm:
    titulo: str = ""
    data: str = ""
    hora: str = ""
    repeticao: str = "nenhuma"
    dias: list[str] = field(default_factory=list)
    dia_mes: str = ""
    ultimo_dia: str = "SU"
    intervalo_n: str = "1"
    intervalo_unidade: str = "meses"
    rrule: str = ""
    onde: str = ""
    insistir: str = ""
    insistir_max: str = ""
    descricao: str = ""

    @classmethod
    def from_task(cls, fm: dict[str, Any], description: str) -> TaskForm:
        f = cls(titulo=fm.get("titulo", ""), descricao=description)
        when = str(fm.get("quando") or "")
        f.data, _, f.hora = when.partition(" ")
        if fm.get("intervalo_apos_conclusao"):
            f.repeticao = "intervalo"
            try:
                d = Duration.parse(fm["intervalo_apos_conclusao"])
                unit = {"days": "dias", "weeks": "semanas", "months": "meses", "years": "anos"}
                f.intervalo_n, f.intervalo_unidade = str(d.amount), unit.get(d.unit, "dias")
            except DurationError:
                f.repeticao, f.rrule = "personalizada", ""
        elif fm.get("repetir"):
            f.repeticao, f.rrule = "personalizada", str(fm["repetir"])
            parsed = parse_simple_rrule(str(fm["repetir"]))
            if parsed:
                f.repeticao = parsed["kind"]
                f.dias = parsed.get("days", [])
                f.dia_mes = parsed.get("monthday", "")
                f.ultimo_dia = parsed.get("lastday", "SU")
        if fm.get("projeto"):
            f.onde = f"projeto:{fm['projeto']}"
        elif fm.get("area"):
            f.onde = f"area:{fm['area']}"
        nag = fm.get("insistir")
        f.insistir = "não" if nag in ("não", False) else str(nag or "")
        f.insistir_max = str(fm.get("insistir_max") or "")
        return f

    @classmethod
    def from_post(cls, form) -> TaskForm:
        return cls(
            titulo=(form.get("titulo") or "").strip(),
            data=form.get("data") or "",
            hora=form.get("hora") or "",
            repeticao=form.get("repeticao") or "nenhuma",
            dias=form.getlist("dias") if hasattr(form, "getlist") else [],
            dia_mes=form.get("dia_mes") or "",
            ultimo_dia=form.get("ultimo_dia") or "SU",
            intervalo_n=form.get("intervalo_n") or "1",
            intervalo_unidade=form.get("intervalo_unidade") or "meses",
            rrule=(form.get("rrule") or "").strip(),
            onde=form.get("onde") or "",
            insistir=form.get("insistir") or "",
            insistir_max=(form.get("insistir_max") or "").strip(),
            descricao=form.get("descricao") or "",
        )

    def to_fields(self) -> dict[str, Any]:
        """Frontmatter fields (None = remove). Raises FormError."""
        errors: dict[str, str] = {}
        if not self.titulo:
            errors["titulo"] = "informe o título"
        if self.hora and not self.data:
            errors["data"] = "informe a data para usar a hora"
        quando = f"{self.data} {self.hora}".strip() if self.data else None
        repetir = intervalo = None
        kind = self.repeticao
        if kind == "diaria":
            repetir = "FREQ=DAILY"
        elif kind == "semanal":
            days = [d for d, _ in WEEKDAYS if d in self.dias]
            if not days:
                errors["dias"] = "escolha pelo menos um dia da semana"
            repetir = f"FREQ=WEEKLY;BYDAY={','.join(days)}"
        elif kind == "mensal_dia":
            day = self.dia_mes or (self.data[8:10] if len(self.data) >= 10 else "")
            if not day.isdigit() or not 1 <= int(day) <= 31:
                errors["dia_mes"] = "informe o dia do mês (1 a 31)"
            else:
                repetir = f"FREQ=MONTHLY;BYMONTHDAY={int(day)}"
        elif kind == "mensal_ultimo":
            repetir = f"FREQ=MONTHLY;BYDAY=-1{self.ultimo_dia}"
        elif kind == "intervalo":
            try:
                intervalo = str(Duration.parse(f"{self.intervalo_n} {self.intervalo_unidade}"))
            except DurationError as exc:
                errors["intervalo_n"] = str(exc)
        elif kind == "personalizada":
            if not self.rrule:
                errors["rrule"] = "informe a regra (ex.: FREQ=WEEKLY;BYDAY=MO)"
            repetir = self.rrule.removeprefix("RRULE:")
        if self.insistir_max and (not self.insistir_max.isdigit() or int(self.insistir_max) < 1):
            errors["insistir_max"] = "informe um número inteiro a partir de 1"
        area = projeto = None
        if self.onde.startswith("area:"):
            area = self.onde[5:]
        elif self.onde.startswith("projeto:"):
            projeto = self.onde[8:]
        if errors:
            raise FormError(errors)
        recurring = bool(repetir or intervalo)
        return {
            "titulo": self.titulo,
            "modo": "recorrente" if recurring else "unica",
            "quando": quando,
            "repetir": repetir,
            "intervalo_apos_conclusao": intervalo,
            "insistir": self.insistir or None,
            "insistir_max": int(self.insistir_max) if self.insistir_max else None,
            "area": area,
            "projeto": projeto,
        }


def parse_simple_rrule(rule: str) -> dict[str, Any] | None:
    parts = dict(
        p.split("=", 1) for p in rule.upper().removeprefix("RRULE:").split(";") if "=" in p
    )
    freq = parts.pop("FREQ", None)
    if freq == "DAILY" and not parts:
        return {"kind": "diaria"}
    if freq == "WEEKLY" and set(parts) == {"BYDAY"}:
        days = parts["BYDAY"].split(",")
        if all(d in dict(WEEKDAYS) for d in days):
            return {"kind": "semanal", "days": days}
    if freq == "MONTHLY" and set(parts) == {"BYMONTHDAY"} and parts["BYMONTHDAY"].isdigit():
        return {"kind": "mensal_dia", "monthday": parts["BYMONTHDAY"]}
    if freq == "MONTHLY" and set(parts) == {"BYDAY"}:
        m = re.match(r"^-1(MO|TU|WE|TH|FR|SA|SU)$", parts["BYDAY"])
        if m:
            return {"kind": "mensal_ultimo", "lastday": m.group(1)}
    return None


def describe_repeat(task: dict[str, Any]) -> str | None:
    if task.get("interval_after_done"):
        return f"{task['interval_after_done']} após concluir"
    rule = task.get("repeat")
    if not rule:
        return None
    parsed = parse_simple_rrule(rule)
    if not parsed:
        return rule
    if parsed["kind"] == "diaria":
        return "todo dia"
    if parsed["kind"] == "semanal":
        names = dict(WEEKDAYS)
        return "toda " + ", ".join(names[d] for d in parsed["days"])
    if parsed["kind"] == "mensal_dia":
        return f"todo dia {parsed['monthday']}"
    return f"último(a) {WEEKDAY_NAMES[parsed['lastday']]} do mês"


def place_choices(db, areas_folder: str, projects_folder: str) -> list[tuple[str, list]]:
    """[(group label, [(value, label)])] for folders that have an index note."""
    groups = []
    for label, folder, prefix in (
        ("Projetos", projects_folder, "projeto"),
        ("Áreas", areas_folder, "area"),
    ):
        rows = db.query("SELECT path FROM files WHERE path LIKE ?", (f"{folder}/%/%.md",))
        options = {}
        for row in rows:
            rel = row["path"][len(folder) + 1 :]
            parts = rel.split("/")
            if len(parts) != 2:
                continue
            name = parts[0]
            stem = posixpath.splitext(parts[1])[0]
            if stem in (f"_{name}", name):
                target = f"{folder}/{name}/{stem}"
                options[name] = (f"{prefix}:[[{target}|{name}]]", name)
        groups.append((label, [options[k] for k in sorted(options)]))
    return groups


def place_label(task: dict[str, Any]) -> str | None:
    for key in ("project", "area"):
        parsed = parse_link(task.get(key))
        if parsed:
            return parsed[1]
    return None
