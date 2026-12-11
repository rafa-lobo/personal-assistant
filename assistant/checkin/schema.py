"""Check-in schema (`_sistema/checkin/schema.json`): the single contract of fields.

No question lives in code. The schema defines check-in kinds (e.g. a morning and
an evening one), their fields, conditions and the metadata keys of a daily file.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

FIELD_TYPES = {"pick", "escala1a5", "binario", "gotas", "texto"}
BINARY = ("sim", "não")
_DROPS = re.compile(r"^\s*(\d+)\s*(gts?|gotas?)?\s*$", re.IGNORECASE)


class SchemaError(ValueError):
    pass


@dataclass
class Field:
    name: str
    question: str
    type: str
    options: list[dict[str, Any]] = field(default_factory=list)
    condition: dict[str, Any] | None = None
    has_else: bool = False
    else_value: Any = None
    skippable: bool = False
    rest_question: str | None = None
    shortcuts: list[str] = field(default_factory=list)
    drop_range: tuple[int, int] = (1, 20)
    default_from: str | None = None
    anchors: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> Field:
        try:
            name, ftype = raw["campo"], raw["tipo"]
        except KeyError as exc:
            raise SchemaError(f"campo sem '{exc.args[0]}' no schema") from None
        if ftype not in FIELD_TYPES:
            raise SchemaError(f"tipo desconhecido '{ftype}' no campo '{name}'")
        cond = raw.get("quando")
        if cond is not None and (
            not isinstance(cond, dict) or "campo" not in cond or "em" not in cond
        ):
            raise SchemaError(f"'quando' inválido no campo '{name}'")
        rng = raw.get("faixa_gotas") or [1, 20]
        return cls(
            name=name,
            question=raw.get("pergunta", name),
            type=ftype,
            options=list(raw.get("opcoes") or []),
            condition=cond,
            has_else="senao" in raw,
            else_value=raw.get("senao"),
            skippable=bool(raw.get("pulavel")),
            rest_question=raw.get("pergunta_descanso"),
            shortcuts=[str(s) for s in raw.get("atalhos") or []],
            drop_range=(int(rng[0]), int(rng[1])),
            default_from=raw.get("default_de"),
            anchors={str(k): str(v) for k, v in (raw.get("ancoras") or {}).items()},
        )

    def option_values(self) -> list[str]:
        return [str(o["v"]) for o in self.options]


@dataclass
class CheckinKind:
    name: str
    title: str
    fields: list[Field]
    time_key: str | None
    status_key: str | None

    @property
    def field_names(self) -> list[str]:
        return [f.name for f in self.fields]


class CheckinSchema:
    def __init__(self, raw: dict[str, Any]):
        self.raw = raw
        try:
            kinds_raw = raw["checkins"]
        except KeyError:
            raise SchemaError("schema sem 'checkins'") from None
        self.modes: list[str] = list(raw.get("modos") or [])
        dm = raw.get("default_modo") or {}
        self.default_mode_workday = dm.get("dia_util")
        self.default_mode_offday = dm.get("dia_nao_util")
        self.scale = list((raw.get("escalas") or {}).get("1a5") or [])
        if not self.scale:
            self.scale = [{"v": i, "e": str(i)} for i in range(1, 6)]
        meta = raw.get("metadados") or {}
        self.always_keys: list[str] = list(meta.get("sempre") or ["data", "modo", "dia_util"])
        self.preserved_keys: list[str] = [
            k for k in (raw.get("campos_preservados") or {}) if not k.startswith("$")
        ]
        self.kinds: dict[str, CheckinKind] = {}
        for name, kraw in kinds_raw.items():
            keys = list(meta.get(name) or [])
            status_key = next((k for k in keys if k.endswith("_status")), None)
            time_key = next((k for k in keys if k != status_key), None)
            self.kinds[name] = CheckinKind(
                name=name,
                title=kraw.get("titulo", name),
                fields=[Field.from_raw(f) for f in kraw.get("campos") or []],
                time_key=time_key,
                status_key=status_key,
            )
        if not self.kinds:
            raise SchemaError("schema sem nenhum check-in")
        self.mode_key = "modo"
        self.date_key = self.always_keys[0] if self.always_keys else "data"
        self.workday_key = "dia_util"

    @classmethod
    def from_json(cls, text: str) -> CheckinSchema:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SchemaError(f"schema.json inválido (linha {exc.lineno})") from None
        if not isinstance(raw, dict):
            raise SchemaError("schema.json deve ser um objeto")
        return cls(raw)

    @property
    def kind_names(self) -> list[str]:
        return list(self.kinds)

    def kind(self, name: str) -> CheckinKind:
        if name not in self.kinds:
            raise SchemaError(f"check-in desconhecido: {name}")
        return self.kinds[name]

    def mode_field(self) -> Field | None:
        for k in self.kinds.values():
            for f in k.fields:
                if f.name == self.mode_key:
                    return f
        return None

    def kind_of_field(self, name: str) -> str | None:
        for k in self.kinds.values():
            if name in k.field_names:
                return k.name
        return None

    def default_mode(self, workday: bool) -> str | None:
        return self.default_mode_workday if workday else self.default_mode_offday


def normalize_drops(value: Any) -> str | None:
    """'10', 10, '10gts' -> '10gts'; 'não'/'nao' -> 'não'. None if unparseable."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    s = str(value).strip()
    if s.lower() in ("não", "nao"):
        return "não"
    m = _DROPS.match(s)
    return f"{int(m.group(1))}gts" if m else None
