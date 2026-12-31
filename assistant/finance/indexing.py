"""Index handlers for the finance folder: typed notes and the CSV files in Dados/."""

from __future__ import annotations

import json
import sqlite3

from ..runtime import Runtime
from ..vault.paths import canonical, finance_data, within
from . import looks, money
from .ledger import Ledger, LedgerError, row_version
from .links import parse as parse_link
from .model import (
    ACCOUNT_KINDS,
    DEFAULT_SPACE,
    NATURES,
    PENDING,
    SLUG,
    FinanceError,
    account_history,
    parse_date,
    transaction_problem,
)

TABLES = (
    "finance_accounts",
    "finance_categories",
    "finance_transactions",
    "finance_balances",
    "finance_bills",
    "finance_sources",
    "finance_recurrences",
)


def _day_of_month(value: object) -> bool:
    return value is None or (type(value) is int and 1 <= value <= 31)


def _one_of(value: object, known) -> str | None:
    """An unknown look is ignored: it must never cost the account or category."""
    return value if isinstance(value, str) and value in known else None


def make_note_handlers(runtime: Runtime):
    def account(conn: sqlite3.Connection, path: str, fm: dict, text: str) -> list[str]:
        if not within(path, runtime.config.folder("financas")):
            return []
        errors = []
        account_id = str(fm.get("id") or "")
        if not SLUG.fullmatch(account_id):
            errors.append("conta: 'id' deve usar letras minúsculas, números e hífen")
        if fm.get("tipo_conta") not in tuple(ACCOUNT_KINDS):
            errors.append("conta: 'tipo_conta' deve ser " + ", ".join(ACCOUNT_KINDS))
        for key in ("fechamento", "vencimento"):
            if not _day_of_month(fm.get(key)):
                errors.append(f"conta: '{key}' deve ser um dia de 1 a 31")
        if (
            not errors
            and conn.execute(
                "SELECT 1 FROM finance_accounts WHERE id = ? AND path != ?", (account_id, path)
            ).fetchone()
        ):
            errors.append(f"conta: id repetido ({account_id})")
        if errors:
            return errors
        history = account_history(fm)
        conn.execute(
            "INSERT OR REPLACE INTO finance_accounts"
            " (path, id, name, kind, space, closing_day, due_day, active,"
            " institution, initials, logo, cycles, spaces, history_error)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                path,
                account_id,
                str(fm.get("nome") or account_id),
                fm["tipo_conta"],
                history["space"],
                fm.get("fechamento"),
                fm.get("vencimento"),
                int(fm.get("ativa") is not False),
                str(fm.get("instituicao") or "")[:60] or None,
                str(fm.get("sigla") or "")[:2].upper() or None,
                looks.known_logo(fm.get("logo")),
                json.dumps(history["cycles"]),
                json.dumps(history["spaces"]),
                history["history_error"],
            ),
        )
        # A bad list is reported and left unused. It must not cost the account.
        return [f"conta: {history['history_error']}"] if history["history_error"] else []

    def categories(conn: sqlite3.Connection, path: str, fm: dict, text: str) -> list[str]:
        if not within(path, runtime.config.folder("financas")):
            return []
        items = fm.get("categorias")
        if items is None:
            return []
        if not isinstance(items, list):
            return ["'categorias' deve ser uma lista"]
        errors = []
        for position, item in enumerate(items):
            item = item if isinstance(item, dict) else {}
            category_id = str(item.get("id") or "")
            nature = item.get("natureza", "despesa")
            own_bank = str(item.get("proprio_banco") or "")
            if not SLUG.fullmatch(category_id) or not item.get("nome"):
                errors.append(f"categoria {position + 1}: precisa de 'id' e 'nome' válidos")
            elif nature not in tuple(NATURES):
                errors.append(f"categoria {category_id}: natureza desconhecida")
            elif own_bank and not (own_bank.isdecimal() and len(own_bank) <= 3):
                errors.append(f"categoria {category_id}: 'proprio_banco' é o número do banco")
            elif conn.execute(
                "SELECT 1 FROM finance_categories WHERE id = ?", (category_id,)
            ).fetchone():
                errors.append(f"categoria repetida: {category_id}")
            else:
                conn.execute(
                    "INSERT INTO finance_categories"
                    " (path, id, label, grp, nature, essential, position, own_bank, icon)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        path,
                        category_id,
                        str(item["nome"]),
                        str(item.get("grupo") or "Outros"),
                        nature,
                        int(item.get("essencial") is True),
                        position,
                        own_bank.zfill(3) if own_bank else None,
                        _one_of(item.get("icone"), looks.CATEGORY_ICONS),
                    ),
                )
        return errors

    def recurrence(conn: sqlite3.Connection, path: str, fm: dict, text: str) -> list[str]:
        if not within(path, runtime.config.folder("financas")):
            return []
        try:
            data = _recurrence(fm)
        except (FinanceError, money.MoneyError, ValueError) as exc:
            return [f"recorrência: {exc}"]
        if conn.execute(
            "SELECT 1 FROM finance_recurrences WHERE id = ? AND path != ?", (data["id"], path)
        ).fetchone():
            return [f"recorrência: id repetido ({data['id']})"]
        conn.execute(
            "INSERT OR REPLACE INTO finance_recurrences (path, id, data) VALUES (?, ?, ?)",
            (path, data["id"], json.dumps(data, ensure_ascii=False)),
        )
        return []

    return {"conta": account, "categorias": categories, "recorrencia": recurrence}


def _recurrence(fm: dict) -> dict:
    """A recurrence note's keys, checked."""
    said = {k: str(v) if v is not None else "" for k, v in fm.items()}
    if not SLUG.fullmatch(said.get("id", "")):
        raise FinanceError("'id' deve usar letras minúsculas, números e hífen")
    period, situation = said.get("periodicidade"), said.get("situacao")
    if period not in ("mensal", "anual") or situation not in ("ativa", "pausada", "ignorada"):
        raise FinanceError("'periodicidade' ou 'situacao' desconhecida")
    day, month = fm.get("dia"), fm.get("mes") or 0
    if day is None or not _day_of_month(day):
        raise FinanceError("'dia' deve ser um dia de 1 a 31")
    if type(month) is not int or not 0 <= month <= 12 or (period == "anual" and not month):
        raise FinanceError("'mes' deve ser um mês de 1 a 12")
    low, high = (  # typed by hand without quotes, an amount is a number
        money.parse_stored(f"{v:.2f}" if type(v) in (int, float) else str(v or ""))
        for v in (fm.get("valor_min"), fm.get("valor_max"))
    )
    if not 0 < low <= high:
        raise FinanceError("'valor_min' e 'valor_max' formam uma faixa maior que zero")
    since = said.get("desde", "")
    parse_date(f"{since}-01", "desde")
    return {
        "id": said["id"],
        "name": said.get("nome") or said["id"],
        "account": said.get("conta", ""),
        "inflow": said.get("sentido") == "entrada",
        "period": period,
        "day": day,
        "month": month,
        "low": low,
        "high": high,
        "category": said.get("categoria", ""),
        "description": said.get("descricao", ""),
        "party": said.get("contraparte", ""),
        "since": since,
        "situation": situation,
        "by": [said.get("decidido_por", ""), said.get("aprovacao", "")],
    }


def data_kind(path: str, runtime: Runtime) -> str | None:
    """Which finance file this is, or None."""
    data = finance_data(runtime.config)
    if not path.lower().endswith(".csv") or not within(path, data):
        return None
    inside = canonical(path)[len(canonical(data)) + 1 :].split("/")
    for kind, folder in (
        ("transactions", "Lançamentos"),
        ("balances", "Saldos"),
        ("bills", "Faturas"),
    ):
        if len(inside) > 1 and inside[0] == canonical(folder):
            return kind
    return "sources" if inside == [canonical("Conexões.csv")] else None


def _transaction(conn, path: str, row: dict[str, str]) -> str | None:
    if problem := transaction_problem(row):
        return problem
    if conn.execute(
        "SELECT 1 FROM finance_transactions WHERE id = ? AND path != ?", (row["id"], path)
    ).fetchone():
        return "id também existe em outro arquivo"
    override = row.get("espaco_editado") or None
    warning = None
    if row.get("vinculo") and not parse_link(row["vinculo"]):
        warning = "vinculo inválido: desfaça em Revisar"
    if override and not SLUG.fullmatch(override):
        override, warning = None, "espaco_editado inválido: vale o espaço da conta"
    conn.execute(
        "INSERT INTO finance_transactions (path, id, account, source, external_id, batch, date,"
        " competence, cash_date, cents, description, category, state, bank_status, space, parent,"
        " version, data, space_override, link, link_suggested)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            path,
            row["id"],
            row["conta"],
            row.get("origem") or "manual",
            row.get("id_externo") or None,
            row.get("lote") or None,
            row["data"],
            row.get("competencia") or row["data"][:7],
            row.get("data_caixa") or None,
            money.parse_stored(row["valor"]),
            row.get("descricao", ""),
            row.get("categoria") or None,
            row.get("estado") or PENDING,
            row.get("status_banco") or None,
            row.get("espaco") or DEFAULT_SPACE,
            row.get("parte_de") or None,
            row_version(row),
            json.dumps(row, ensure_ascii=False),
            override,
            row.get("vinculo") or None,
            row.get("vinculo_sugerido") or None,
        ),
    )
    return warning


def _balance(conn, path: str, row: dict[str, str]) -> str | None:
    conn.execute(
        "INSERT INTO finance_balances (path, id, account, date, cents, source)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            path,
            row["id"],
            row.get("conta", ""),
            parse_date(row.get("data")).isoformat(),
            money.parse_stored(row.get("valor", "")),
            row.get("origem") or "manual",
        ),
    )
    return None


def _facts(cell: str | None) -> str | None:
    """A bill's list of the bank's facts, or nothing if any entry can't be read."""
    try:
        found = json.loads(cell or "[]")
        for entry in found:
            money.parse_stored(entry.get("valor") or "0")
    except (ValueError, TypeError, AttributeError):
        return None
    return json.dumps(found, ensure_ascii=False) if found else None


def _accepted(row: dict[str, str]) -> str | None:
    """A difference the owner accepted, in the app or by approving it to an AI."""
    by, value = row.get("aceite_por") or "", row.get("aceite_diferenca")
    approved = by.startswith("usuario via ") and row.get("aceite_aprovacao")
    if not value or not (by == "usuario" or approved):
        return None
    try:
        cents = money.parse_stored(value)
    except money.MoneyError:
        return None
    found = {"difference": cents, "note": row.get("aceite_nota") or "", "by": by}
    return json.dumps(found, ensure_ascii=False)


def _bill(conn, path: str, row: dict[str, str]) -> str | None:
    conn.execute(
        "INSERT INTO finance_bills (path, id, account, external_id, due, closing, cents, items,"
        " payments, charges, accepted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            path,
            row["id"],
            row.get("conta", ""),
            row.get("id_externo") or None,
            parse_date(row.get("vencimento"), "vencimento").isoformat(),
            row.get("fechamento") or None,
            money.parse_stored(row.get("valor", "")),
            money.parse_stored(row["soma_itens"]) if row.get("soma_itens") else None,
            _facts(row.get("pagamentos")),
            _facts(row.get("encargos")),
            _accepted(row),
        ),
    )
    return None


def _source(conn, path: str, row: dict[str, str]) -> str | None:
    if not row.get("conta") or not row.get("item"):
        return "conexão sem conta ou item"
    active = row.get("ativa") == "sim"  # anything else imports nothing
    if active and (row.get("aprovado_por") != "usuario" or not row.get("aprovado_em")):
        return "conexão ativa sem a aprovação do dono"
    conn.execute(
        "INSERT INTO finance_sources (path, id, account, item, since, active, proposed, approved)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            path,
            row["id"],
            row["conta"],
            row["item"],
            parse_date(row.get("desde"), "desde").isoformat(),
            int(active),
            int(row.get("ativa") == "proposta"),
            row.get("aprovado_em") or None,
        ),
    )
    return None


_READERS = {"transactions": _transaction, "balances": _balance, "bills": _bill, "sources": _source}


def make_data_handler(runtime: Runtime):
    def handler(conn: sqlite3.Connection, path: str, text: str) -> list[str]:
        kind = data_kind(path, runtime)
        if kind is None:
            return []
        try:
            ledger = Ledger.parse(text)
        except LedgerError as exc:
            return [f"arquivo não indexado: {exc}"]
        problems = list(ledger.problems)
        for record in ledger.records:
            if record.row is None:
                continue
            try:
                problem = _READERS[kind](conn, path, record.row)
            except (FinanceError, money.MoneyError) as exc:
                problem = str(exc)
            if problem:
                problems.append(f"linha {record.line}: {problem}")
        return problems

    def remove(conn: sqlite3.Connection, path: str) -> None:
        for table in TABLES:
            conn.execute(f"DELETE FROM {table} WHERE path = ?", (path,))

    return handler, remove
