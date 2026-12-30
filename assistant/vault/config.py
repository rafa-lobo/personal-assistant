"""Vault configuration (`_sistema/config.yaml`), with defaults and env overrides.

Precedence (lowest to highest):
  1. DEFAULTS below (generic, nothing personal);
  2. the vault's `_sistema/config.yaml`;
  3. environment variables `ASSISTANT_CONFIG__<KEY>[__<SUBKEY>...]`, whose value is
     parsed as YAML. Example: `ASSISTANT_CONFIG__FUSO=Europe/Lisbon` or
     `ASSISTANT_CONFIG__SILENCIO__INICIO="23:00"`.

Keys stay in Portuguese because the file lives in the user's vault.
"""

from __future__ import annotations

import copy
import datetime as dt
import os
import re
import unicodedata
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .frontmatter import FrontmatterError, parse_yaml

CONFIG_PATH = "_sistema/config.yaml"
ENV_PREFIX = "ASSISTANT_CONFIG__"

DEFAULTS: dict[str, Any] = {
    "fuso": "America/Sao_Paulo",
    "lembrar_padrao": "09:00",
    "silencio": {"inicio": "23:00", "fim": "08:00"},
    "notificacoes": {"max_por_hora": 6, "insistir_padrao": "3 horas", "insistir_max_padrao": 3},
    "acompanhamento": {"cobrar_em_padrao": "3 dias"},
    "sincronizacao": {"intervalo_segundos": 60, "nomes_maquinas": []},
    "pastas": {
        "tarefas_sem_area": "0. Inbox/Tarefas",
        "projetos": "1. Projects",
        "areas": "2. Areas",
        "lixeira": "_sistema/lixeira",
        "checkins": "2. Areas/Hábitos/Check-ins/{ano}/{data}.md",
        "reviews_habitos": "2. Areas/Hábitos/Reviews",
        "schema_checkin": "_sistema/checkin/schema.json",
        "feriados": "_sistema/feriados.md",
        "rotinas": "_sistema/rotinas",
        "tipos": "_sistema/tipos",
        "instrucoes_ia": "_sistema/instrucoes-ia.md",
        "financas": "2. Areas/Finanças Pessoais",
    },
    "busca": {"excluir": []},
    "financas": {
        "ativo": False,
        "inicio": None,  # first day to import; None = as far back as the bank gives
        "revisao": {"lembrar": "19:00", "dias": 3},
        "exportacao_compartilhada": {
            "ativa": False,
            "contas": [],
            "espaco": "casal",
            "inicio": None,
            "pasta": None,
        },
    },
    "habitos": [],
    "escalas": [],
}


class ConfigError(ValueError):
    pass


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def env_overrides(environ: dict[str, str] | None = None) -> dict[str, Any]:
    environ = os.environ if environ is None else environ
    result: dict[str, Any] = {}
    for name, raw in environ.items():
        if not name.startswith(ENV_PREFIX):
            continue
        parts = [p.lower() for p in name[len(ENV_PREFIX) :].split("__") if p]
        if not parts:
            continue
        try:
            value = parse_yaml(raw) if raw.strip() else None
        except FrontmatterError:
            value = raw
        node = result
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = value
    return result


class VaultConfig:
    def __init__(self, data: dict[str, Any]):
        self.data = data
        try:
            self.tz = ZoneInfo(str(data["fuso"]))
        except (ZoneInfoNotFoundError, ValueError):
            raise ConfigError(f"fuso inválido: {data.get('fuso')!r}") from None
        if not isinstance(data.get("habitos"), list) or not isinstance(data.get("escalas"), list):
            raise ConfigError("'habitos' e 'escalas' devem ser listas")
        search = data.get("busca")
        if not isinstance(search, dict) or not isinstance(search.get("excluir"), list):
            raise ConfigError("'busca.excluir' deve ser uma lista de pastas")
        _check_finance(data.get("financas"))

    @classmethod
    def load(cls, yaml_text: str | None, environ: dict[str, str] | None = None) -> VaultConfig:
        file_data: dict[str, Any] = {}
        if yaml_text is not None and yaml_text.strip():
            try:
                parsed = parse_yaml(yaml_text)
            except FrontmatterError as exc:
                raise ConfigError(f"config.yaml inválido: {exc}") from None
            if not isinstance(parsed, dict):
                raise ConfigError("config.yaml deve ser um mapa de chaves")
            file_data = parsed
        merged = deep_merge(deep_merge(DEFAULTS, file_data), env_overrides(environ))
        return cls(merged)

    def folder(self, name: str) -> str:
        return str(self.data["pastas"][name]).strip("/")

    @property
    def habits(self) -> list[dict[str, Any]]:
        return list(self.data["habitos"])

    @property
    def scales(self) -> list[str]:
        return [str(s) for s in self.data["escalas"]]

    @property
    def finance_enabled(self) -> bool:
        return self.data["financas"]["ativo"] is True

    @property
    def search_excluded(self) -> list[str]:
        return [str(f) for f in self.data["busca"]["excluir"]]

    @property
    def machine_names(self) -> list[str]:
        return [str(n) for n in self.data["sincronizacao"].get("nomes_maquinas") or []]


def _check_finance(finance: Any) -> None:
    if not isinstance(finance, dict) or not isinstance(finance.get("ativo"), bool):
        raise ConfigError("'financas.ativo' deve ser true ou false")
    start = finance.get("inicio")
    if start is not None and not re.fullmatch(r"\d{4}-\d\d-\d\d", str(start)):
        raise ConfigError("'financas.inicio' deve ser AAAA-MM-DD")
    _check_shared_export(finance.get("exportacao_compartilhada"))
    review = finance.get("revisao")
    if not isinstance(review, dict) or not re.fullmatch(
        r"([01]?\d|2[0-3]):[0-5]\d", str(review.get("lembrar"))
    ):
        raise ConfigError("'financas.revisao.lembrar' deve ser HH:MM")
    if type(review.get("dias")) is not int or review["dias"] < 0:
        raise ConfigError("'financas.revisao.dias' deve ser um número inteiro de dias")


def _check_shared_export(value: Any) -> None:
    key = "financas.exportacao_compartilhada"
    if not isinstance(value, dict) or type(value.get("ativa")) is not bool:
        raise ConfigError(f"{key}.ativa deve ser true ou false")
    slug = r"[a-z0-9]+(?:[.-][a-z0-9]+)*"
    accounts = value.get("contas")
    if not isinstance(accounts, list) or any(
        not isinstance(a, str) or not re.fullmatch(slug, a) for a in accounts
    ):
        raise ConfigError(f"{key}.contas deve listar os IDs das contas compartilhadas")
    space = value.get("espaco")
    if not isinstance(space, str) or not re.fullmatch(slug, space) or space == "pessoal":
        raise ConfigError(f"{key}.espaco deve identificar um espaço compartilhado")
    folder = value.get("pasta")
    if folder is not None and (
        not isinstance(folder, str)
        or not re.fullmatch(r"[\w][\w -]{0,59}", folder)
        or folder != folder.strip()
        or unicodedata.normalize("NFKC", folder).casefold()
        in {"dados", "contas", "recorrências", "recorrencias"}
    ):
        raise ConfigError(f"{key}.pasta deve nomear uma subpasta independente de Finanças")
    start = value.get("inicio")
    if start is not None:
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(start)):
                raise ValueError
            dt.date.fromisoformat(str(start))
        except ValueError:
            raise ConfigError(f"{key}.inicio deve ser uma data AAAA-MM-DD") from None
    if value["ativa"] and not (accounts and folder and start):
        raise ConfigError(f"{key} precisa de contas, pasta e início para ser ativada")
