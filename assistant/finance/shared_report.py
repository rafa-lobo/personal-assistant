"""A shareable projection of the finance index. Only Report cells reach the XLSX writer."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from . import links
from .convert import BILL_PAYMENT, OWN_ACCOUNT
from .derived import LIVE, Derived
from .model import (
    CONFIRMED,
    POSTED,
    STATES,
    bank_text,
    fold,
    parse_date,
)
from .recurrences import CONTRIBUTION

ZONE = ZoneInfo("America/Sao_Paulo")
PAYMENT, MOVEMENT, DEPOSIT, EXPENSE, INCOME, REFUND = range(6)
ROLE = {
    PAYMENT: "Pagamento de fatura",
    MOVEMENT: "Movimentação financeira",
    DEPOSIT: "Contribuição",
    EXPENSE: "Despesa",
    INCOME: "Receita",
    REFUND: "Reembolso ou estorno",
}
METHODS = {
    "PIX": "Pix",
    "TED": "TED",
    "DOC": "DOC",
    "BOLETO": "Boleto",
    "CARTAO": "Cartão de débito",
    "CARTAO_DEBITO": "Cartão de débito",
}
# Only fixed, known-safe bank wording may stand in for an owner-curated label.
# Even a merchant name can be a person's name, and old rows may have raw Pix details.
BANK_LABELS = {
    "compra": "Compra",
    "compra no cartao": "Compra no cartão",
    "pix enviado": "Pix enviado",
    "pix recebido": "Pix recebido",
    "pagamento de boleto": "Pagamento de boleto",
    "tarifa": "Tarifa",
    "pagamento de fatura": "Pagamento de fatura",
    "estorno": "Estorno",
}
SENSITIVE = re.compile(
    r"https?://\S+|www\.\S+|[\w.+-]+@[\w.-]+"
    r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    r"|\b[0-9a-f]{16,}\b"
    r"|(?<!\w)(?:\+?55[ .-]?)?\(?\d{2}\)?[ .-]?\d{4,5}[ .-]?\d{4}(?!\d)"
    r"|\b(?:ag[eê]ncia|conta|CPF|CNPJ)\s*(?:[:#-]\s*)?\d[\d. /-]*",
    re.IGNORECASE,
)


def safe_text(value: str) -> str:
    return bank_text(SENSITIVE.sub("•••", value))


@dataclass(frozen=True)
class Event:
    day: dt.date | dt.datetime
    description: str
    category: str
    cents: int
    method: str
    competence: str
    installment: int | None
    count: int | None
    due: dt.date | None
    classification: str
    role: int
    projected: bool


Cell = str | dt.date | dt.datetime | int | float | None


@dataclass(frozen=True)
class Report:
    month: str
    bank_updated: dt.datetime | None
    summary: tuple[tuple[str, Cell], ...]
    categories: tuple[tuple[str, float], ...]
    methods: tuple[tuple[str, float], ...]
    operations: tuple[tuple[Cell, ...], ...]
    competence: tuple[tuple[Cell, ...], ...]
    future: tuple[tuple[Cell, ...], ...]
    commitment: tuple[tuple[str, float, float], ...]


def _role(row, cells, category, natures, book, space):
    linked = book.links.get(row["id"])
    kind = linked.kind if linked and not linked.broken else None
    if (
        kind == links.PAYMENT
        or cells.get("tipo_banco") == BILL_PAYMENT
        or fold(cells.get("descricao")).strip() == "pagamento de fatura"
    ):
        return PAYMENT
    if kind in links.OFFSETS:
        return REFUND
    if row["cents"] > 0 and category == space + CONTRIBUTION and category in natures:
        return DEPOSIT
    if (
        kind == links.TRANSFER
        or row["id"] in book.settled
        or natures.get(category) == "movimentacao"
        or (cells.get("contraparte") or "").startswith(OWN_ACCOUNT)
    ):
        return MOVEMENT
    if row["cents"] < 0:
        return EXPENSE
    return INCOME


def _description(cells, identity, flags, classification):
    fallback = ROLE[classification]
    edited = cells.get("descricao_editada")
    if not edited and identity["source"] == "manual":
        edited = cells.get("descricao")
    if edited:
        # The display label is specifically intended for display. Strip private facts
        # that were pasted into it, and common identifier formats.
        private_fields = (
            "contraparte",
            "id",
            "id_externo",
            "id_banco",
            "fatura",
            "nota",
            "aprovacao",
            "pergunta",
        )
        private_values = {
            value
            for source in (cells, flags)
            for key in private_fields
            if (value := source.get(key))
        }
        if private_values:
            # Prefer full matches when a private note embeds a shorter identifier.
            ordered = sorted(private_values, key=lambda value: (-len(value), value))
            pattern = "|".join(map(re.escape, ordered))
            edited = re.sub(pattern, "•••", edited, flags=re.IGNORECASE)
        return safe_text(edited) or fallback
    if classification in (EXPENSE, INCOME):
        return BANK_LABELS.get(fold(cells.get("descricao")).strip(), fallback)
    return fallback


def read_events(finance, config, holidays):
    """Use the index's effective view, with stricter publication checks."""
    derived = Derived(finance.db, holidays)
    requested = set(config["contas"])
    accounts = {
        account
        for account in requested
        if account in derived.accounts and derived.accounts[account]["kind"] != "investimento"
    }
    invalid = len(requested - accounts)
    if not accounts:
        return [], [], None, 0, invalid
    categories = {c["id"]: c for c in finance.categories()}
    natures = {key: c["nature"] for key, c in categories.items()}
    allowed = tuple(sorted(accounts))
    placeholders = ",".join("?" for _ in allowed)
    rows = finance.db.query(
        f"SELECT t.* FROM finance_transactions t WHERE {LIVE}"
        f" AND t.account IN ({placeholders}) ORDER BY t.date, t.id",
        allowed,
    )
    # Compare provider identities only within the same ledger account.
    duplicates = {
        (row["account"], row["external_id"])
        for row in finance.db.query(
            "SELECT account, external_id FROM finance_transactions"
            f" WHERE account IN ({placeholders}) AND external_id IS NOT NULL"
            " AND COALESCE(bank_status, '') != 'removido'"
            " GROUP BY account, external_id HAVING count(*) > 1",
            allowed,
        )
    }
    start = str(config["inicio"])
    space = config["espaco"]
    book = derived.links
    events = []
    groups = defaultdict(list)
    skipped = 0
    for row in rows:
        if row["date"] < start:
            continue
        cells = json.loads(row["data"])
        account = derived.accounts[row["account"]]
        parent = derived.parents.get(row["parent"]) if row["parent"] else None
        identity = parent if parent is not None else row
        flags = json.loads(identity["data"]) if parent is not None else cells
        unknown = (
            (row["parent"] and (parent is None or parent["account"] != row["account"]))
            or (
                not row["space_override"]
                and (cells.get("espaco_editado") or account["spaces"] is None)
            )
            or flags.get("alerta") == "possivel_duplicata"
            or (identity["account"], identity["external_id"]) in duplicates
        )
        if unknown:
            skipped += 1
            continue
        # A normalized override must match the stored value; an invalid one is unsafe.
        if derived.space(row) != space:
            continue
        category = book.category(row)
        classification = _role(row, flags, category, natures, book, space)
        label = safe_text(categories[category]["label"]) if category in categories else ""
        state = book.state(row) if label else "pendente"
        day = parse_date(row["date"])
        if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", cells.get("hora") or ""):
            day = dt.datetime.combine(day, dt.time.fromisoformat(cells["hora"]))
        card = account["kind"] == "cartao"
        method = "Cartão de crédito" if card else METHODS.get(flags.get("tipo_banco"), "Conta")
        number, count = flags.get("parcela") or "", flags.get("parcelas") or ""
        valid = (
            (
                number.isascii()
                and number.isdecimal()
                and count.isascii()
                and count.isdecimal()
                and 1 <= int(number) <= int(count) <= 120
                and int(count) > 1
            )
            if len(number) <= 3 and len(count) <= 3
            else False
        )
        due = derived.dates(row).get("data_caixa", row["cash_date"]) if card else None
        event = Event(
            day,
            _description(cells, identity, flags, classification),
            label or "Sem categoria",
            row["cents"],
            method,
            row["competence"],
            int(number) if valid else None,
            int(count) if valid else None,
            parse_date(due) if due else None,
            STATES[state],
            classification,
            identity["bank_status"] != POSTED,
        )
        events.append(event)
        # A bank transaction ID identifies a row, not its purchase. Require an explicit
        # shared purchase key supplied in the source ledger and consistent installment facts.
        key = flags.get("compra_grupo", "")
        if key and valid and classification == EXPENSE:
            groups[row["account"], row["date"], key].append((identity["id"], event))
        else:
            groups[None, len(events)] = [(row["id"], event)]
    operations = []
    for members in groups.values():
        # Split parts can share an installment only when they came from the same parent.
        numbers = defaultdict(set)
        for identity, event in members:
            numbers[event.installment].add(identity)
        if len({e.count for _, e in members}) > 1 or any(len(ids) > 1 for ids in numbers.values()):
            operations.extend([event] for _, event in members)
        else:
            operations.append([event for _, event in members])
    updated = finance.db.query(
        "SELECT DISTINCT i.updated_at FROM finance_sync_items i"
        " JOIN finance_sources s ON s.item = i.item AND s.active = 1"
        " JOIN finance_sync_accounts a ON a.id = s.id AND a.last_success IS NOT NULL"
        f" WHERE i.error IS NULL AND a.error IS NULL AND s.account IN ({placeholders})",
        allowed,
    )
    bank_updated = max(
        (time for r in updated if (time := bank_time(r["updated_at"]))), default=None
    )
    return events, operations, bank_updated, skipped, invalid


def bank_time(value: str | None) -> dt.datetime | None:
    try:
        stamp = dt.datetime.fromisoformat(value or "")
    except ValueError:
        return None
    if stamp.tzinfo is not None:
        return stamp.astimezone(ZONE).replace(tzinfo=None)
    return None


def _operation(group):
    event = group[0]
    amounts = Counter()
    for part in group:
        amounts[part.installment] += part.cents
    installments = ""
    amount = None
    if event.count:
        installments = f"{len(amounts)}/{event.count} conhecidas"
        if len(amounts) == event.count:
            installments = f"{event.count} parcelas"
        elif len(amounts) == 1:
            installments = f"{event.installment}/{event.count} · valor conhecido"
        values = sorted(set(amounts.values()))
        if len(values) == 1:
            amount = values[0] / 100
        else:
            installments += " · valores variáveis"
            amount = " / ".join(f"R$ {abs(v) // 100},{abs(v) % 100:02d}" for v in values)
    descriptions = {part.description for part in group}
    categories = {part.category for part in group}
    labels = {part.classification for part in group}
    return (
        event.day,
        event.description if len(descriptions) == 1 else "Compra parcelada",
        event.category if len(categories) == 1 else "Categorias diversas",
        sum(amounts.values()) / 100,
        event.method,
        installments,
        amount,
        max((part.due for part in group if part.due), default=None),
        event.classification if len(labels) == 1 else "Revisão parcial",
        ROLE[event.role],
    )


def report(month, events, operations, bank_updated):
    in_month = [e for e in events if e.competence == month]
    spending = [e for e in in_month if e.role == EXPENSE]
    future = [
        e
        for e in events
        if e.role == EXPENSE and e.count and e.competence > month and e.day.isoformat()[:7] <= month
    ]
    future.sort(key=lambda e: (e.competence, e.due or dt.date.max, e.day.isoformat()))
    purchases = [g for g in operations if g[0].day.isoformat()[:7] == month]
    purchases.sort(key=lambda g: g[0].day.isoformat())
    by_category, by_method, planned, posted = Counter(), Counter(), Counter(), Counter()
    for event in spending:
        by_category[event.category] -= event.cents
        by_method[event.method] -= event.cents
    for event in future:
        (planned if event.projected else posted)[event.competence] -= event.cents
    expenses = sum(by_category.values())
    income = sum(e.cents for e in in_month if e.role == INCOME)
    refunds = sum(e.cents for e in in_month if e.role == REFUND)
    return Report(
        month,
        bank_updated,
        (
            ("Despesas por competência", expenses / 100),
            (
                "Compras realizadas no mês · valor conhecido",
                -sum(e.cents for group in purchases for e in group if e.role == EXPENSE) / 100,
            ),
            ("Receitas", income / 100),
            ("Reembolsos e estornos vinculados", refunds / 100),
            ("Receitas e reembolsos", (income + refunds) / 100),
            (
                "Contribuições para a conta",
                sum(e.cents for e in in_month if e.role == DEPOSIT) / 100,
            ),
            ("Despesas líquidas de reembolsos", (expenses - refunds) / 100),
            (
                "Lançamentos pendentes de classificação",
                sum(e.classification != STATES[CONFIRMED] for e in in_month),
            ),
        ),
        tuple((label, cents / 100) for label, cents in sorted(by_category.items())),
        tuple((label, cents / 100) for label, cents in sorted(by_method.items())),
        tuple(_operation(group) for group in purchases),
        tuple(
            (
                e.day,
                e.description,
                e.category,
                e.cents / 100,
                e.method,
                e.installment,
                e.count,
                e.due,
                e.classification,
            )
            for e in spending
        ),
        tuple(
            (
                e.competence,
                e.due,
                e.description,
                e.category,
                f"{e.installment}/{e.count}",
                e.cents / 100,
                "Prevista" if e.projected else "Efetivada",
            )
            for e in future
        ),
        tuple(
            (key, planned[key] / 100, posted[key] / 100)
            for key in sorted(planned.keys() | posted.keys())
        ),
    )
