"""Recurrences: what comes back every month or year.

One note per recurrence in `Recorrências/`, confirmed or ignored by the owner. Suggestions and
what is due are derived from the ledger when read, and never stored.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

from ..storage.base import AlreadyExists, NotFound, VersionConflict
from ..vault.frontmatter import Document, FrontmatterError
from ..vault.service import safe_filename, unique_path
from . import money, suggest
from .convert import BILL_PAYMENT
from .derived import Derived
from .model import (
    CONFIRMED,
    REMOVED,
    FinanceError,
    add_months,
    day_in_month,
    parse_date,
    plain_text,
    slug,
)
from .service import VIA, FinanceService, audit_actor, decider, view

MONTHLY, YEARLY = "mensal", "anual"
PERIODS = {MONTHLY: "Mensal", YEARLY: "Anual"}
ACTIVE, PAUSED, IGNORED = "ativa", "pausada", "ignorada"
SITUATIONS = (ACTIVE, PAUSED, IGNORED)
PAID, COMING, MISSING = "paga", "prevista", "atrasada"
CONTRIBUTION = ".minha-contribuicao"

GAPS = {MONTHLY: (25, 36), YEARLY: (350, 380)}
NEEDED = {MONTHLY: 3, YEARLY: 2}
STILL_GOING = {MONTHLY: 45, YEARLY: 400}  # days since the last one
WINDOW = {MONTHLY: 14, YEARLY: 45}  # how far from the expected day a payment counts
DAY_SPREAD = 5
AMOUNT_SPREAD = 1.5  # the largest over the smallest
SLACK = 0.1  # the range a confirmed recurrence gets around what was seen
NEW_PRICE = 0.3
_MONTHS = """jan fev mar abr mai jun jul ago set out nov dez janeiro fevereiro marco abril maio
junho julho agosto setembro outubro novembro dezembro"""
MONTH_WORDS = frozenset(_MONTHS.split())
GRACE_DAYS = 3  # the bank takes a while to show a payment
LATE_SHOWN_DAYS = 15
DUE_DAYS = 7
TASK_TITLE = "Pagar ou agendar as contas do mês"


@dataclass
class Recurrence:
    id: str
    name: str
    account: str  # "" means any
    inflow: bool
    period: str
    day: int
    month: int  # of a yearly one
    low: int  # cents, positive
    high: int
    category: str
    description: str  # with `party`, who is paid, as suggest.merchant says it
    party: str
    since: str  # AAAA-MM: nothing is expected before it
    situation: str = ACTIVE
    path: str = ""

    @property
    def key(self) -> tuple[str, str, bool]:
        return (self.description, self.party, self.inflow)


@dataclass
class Suggestion:
    id: str
    name: str
    account: str
    key: tuple[str, str, bool]
    period: str
    day: int
    month: int
    low: int
    high: int
    category: str
    last: dt.date
    count: int


@dataclass
class Due:
    recurrence: Recurrence
    expected: dt.date
    state: str
    row: dict[str, Any] | None = None

    @property
    def cents(self) -> int:
        """What was paid, else the middle of the range. Negative is money out."""
        if self.row:
            return self.row["centavos"]
        middle = (self.recurrence.low + self.recurrence.high) // 2
        return middle if self.recurrence.inflow else -middle


def _date(value: object) -> dt.date | None:
    try:
        return parse_date(value)
    except FinanceError:
        return None


def stored(finance: FinanceService) -> list[Recurrence]:
    """Every recurrence note the owner decided, ignored ones included."""
    finance.require()
    out = []
    for found in finance.db.query("SELECT path, data FROM finance_recurrences ORDER BY path"):
        data = json.loads(found["data"])
        by = data.pop("by")
        if by[0] != "usuario" and not (by[0].startswith(VIA) and by[1]):
            continue
        out.append(Recurrence(path=found["path"], **data))
    return out


def get(finance: FinanceService, recurrence_id: str) -> Recurrence:
    for found in stored(finance):
        if found.id == recurrence_id:
            return found
    raise FinanceError("recorrência não encontrada")


def rows(finance: FinanceService) -> list[dict[str, Any]]:
    """The payments as the bank made them: a split one whole."""
    found = finance.db.query(
        "SELECT t.* FROM finance_transactions t WHERE COALESCE(t.bank_status, '') != ?"
        " AND t.parent IS NULL ORDER BY t.date, t.id",
        (REMOVED,),
    )
    return [view(r) for r in found]


def paid_to(row: dict[str, Any]) -> tuple[str, str, bool] | None:
    """Who a recurrence pays, or is paid by. The counterparty says it when the bank names
    one, since the description may change every month (a reference, a month's name)."""
    found = suggest.merchant(row)
    if not found:
        return None
    description, party, inflow = found
    if party:
        return "", party, inflow
    return " ".join(w for w in description.split() if w not in MONTH_WORDS), "", inflow


def _repeats(row: dict[str, Any]) -> bool:
    """Not an installment, and not the payment of a card."""
    count = str(row.get("parcelas") or "")
    installment = count.isdecimal() and int(count) > 1
    return not installment and row.get("tipo_banco") != BILL_PAYMENT


def _spread(days: list[int]) -> tuple[int, int]:
    """(typical day, the farthest from it) of days of the month, across its turn."""
    if max(days) - min(days) > 20:
        days = [d + 31 if d <= 10 else d for d in days]
    middle = sorted(days)[len(days) // 2]
    return (middle - 1) % 31 + 1, max(abs(d - middle) for d in days)


def _chain(found: list[tuple[dt.date, dict]], period: str) -> list[tuple[dt.date, dict]] | None:
    """The latest run of one payment per period, or None."""
    low, high = GAPS[period]
    chain = [found[-1]]
    for day, row in reversed(found[:-1]):
        gap = (chain[0][0] - day).days
        if low <= gap <= high:
            chain.insert(0, (day, row))
        elif gap < low and len(chain) < NEEDED[period]:
            return None  # more than one a period
        else:
            break
    return chain if len(chain) >= NEEDED[period] else None


def detect(history: list[dict[str, Any]], today: dt.date) -> list[Suggestion]:
    """What has come back regularly and still does."""
    groups: dict[tuple, list] = defaultdict(list)
    for row in history:
        key = paid_to(row)
        day = _date(row.get("data"))
        if key and day and day <= today and _repeats(row):
            groups[row["conta"], *key].append((day, row))
    out = []
    for (account, *key), found in groups.items():
        for period in (MONTHLY, YEARLY):
            chain = _chain(found, period)
            if not chain or (today - chain[-1][0]).days > STILL_GOING[period]:
                continue
            amounts = [abs(r["centavos"]) for _, r in chain]
            day, off = _spread([d.day for d, _ in chain])
            if min(amounts) == 0 or max(amounts) > AMOUNT_SPREAD * min(amounts):
                continue
            if off > DAY_SPREAD:
                continue
            categories = Counter(
                r["categoria"] for _, r in chain if r.get("categoria") and r["estado"] == CONFIRMED
            )
            last = chain[-1][1]
            digest = hashlib.sha1("|".join((account, *map(str, key))).encode()).hexdigest()
            out.append(
                Suggestion(
                    id=f"s{digest[:12]}",
                    name=last["titulo"] or "Sem descrição",
                    account=account,
                    key=tuple(key),
                    period=period,
                    day=day,
                    month=chain[-1][0].month if period == YEARLY else 0,
                    low=round(min(amounts) * (1 - SLACK)),
                    high=round(max(amounts) * (1 + SLACK)),
                    category=next(iter(categories.most_common(1)), ("", 0))[0]
                    or str(last.get("categoria") or ""),
                    last=chain[-1][0],
                    count=len(chain),
                )
            )
            break
    return sorted(out, key=lambda s: (s.period, s.day, s.name))


def suggested(finance: FinanceService, derived: Derived | None = None) -> list[Suggestion]:
    """Detected, and neither confirmed nor ignored. Money moving between own accounts is
    left out; a contribution to another space is not."""
    finance.require()
    derived = derived or finance._derived()
    natures = finance.natures()
    decided = [(r.account, r.key) for r in stored(finance)]
    history = []
    for row in rows(finance):
        category = str(row.get("categoria") or "")
        linked = row.get("vinculo") or row["id"] in derived.links.settled
        moved = linked or natures.get(category) == "movimentacao"
        if moved and not category.endswith(CONTRIBUTION):
            continue
        history.append(row)
    return [
        s
        for s in detect(history, finance.today())
        if (s.account, s.key) not in decided and ("", s.key) not in decided
    ]


def _expected(recurrence: Recurrence, today: dt.date) -> list[str]:
    """The months to look at, AAAA-MM."""
    if recurrence.period == MONTHLY:
        months = [add_months(f"{today:%Y-%m}", n) for n in (-1, 0, 1)]
    else:
        months = [f"{today.year + n:04d}-{recurrence.month:02d}" for n in (-1, 0, 1)]
    return [m for m in months if m >= recurrence.since]


def matches(recurrence: Recurrence, row: dict[str, Any], *, in_range: bool = False) -> bool:
    """Whether a row is this recurrence's. Somewhat out of range still counts, so that a
    new price doesn't read as not paid."""
    if recurrence.account not in ("", row["conta"]) or not _repeats(row):
        return False
    if paid_to(row) != recurrence.key:
        return False
    low, high = recurrence.low, recurrence.high
    if not in_range:
        low, high = round(low * (1 - NEW_PRICE)), round(high * (1 + NEW_PRICE))
    return low <= abs(row["centavos"]) <= high


def occurrences(
    recurrence: Recurrence, history: list[dict[str, Any]], today: dt.date, holidays
) -> list[Due]:
    found = [(d, r) for r in history if matches(recurrence, r) and (d := _date(r.get("data")))]
    used: set[str] = set()
    out = []
    for month in _expected(recurrence, today):
        expected = holidays.next_business_day(day_in_month(month, recurrence.day))
        fits = [
            (not matches(recurrence, r, in_range=True), abs((d - expected).days), r["id"], r)
            for d, r in found
            if r["id"] not in used and abs((d - expected).days) <= WINDOW[recurrence.period]
        ]
        if fits:
            row = min(fits, key=lambda f: f[:3])[3]
            used.add(row["id"])
            out.append(Due(recurrence, expected, PAID, row))
        else:
            late = expected < today - dt.timedelta(days=GRACE_DAYS)
            out.append(Due(recurrence, expected, MISSING if late else COMING))
    return out


def next_due(found: list[Due], today: dt.date) -> Due | None:
    """The first still to be paid, leaving behind the long missed; else the last paid."""
    since = today - dt.timedelta(days=LATE_SHOWN_DAYS)
    open_ = [d for d in found if d.state != PAID and d.expected >= since]
    return open_[0] if open_ else (found[-1] if found else None)


def status(finance: FinanceService) -> list[tuple[Recurrence, Due | None]]:
    """Every confirmed recurrence with what comes next, soonest first."""
    today, history = finance.today(), rows(finance)
    out = []
    for recurrence in stored(finance):
        if recurrence.situation == IGNORED:
            continue
        due = None
        if recurrence.situation == ACTIVE:
            found = occurrences(recurrence, history, today, finance.runtime.holidays)
            due = next_due(found, today)
        out.append((recurrence, due))
    return sorted(out, key=lambda x: (x[1] is None, x[1] and x[1].expected, x[0].name))


def due_soon(finance: FinanceService, days: int = DUE_DAYS) -> list[Due]:
    """Unpaid in the next days, or lately missed. Money in is not something to pay."""
    today, history = finance.today(), rows(finance)
    since, until = today - dt.timedelta(days=LATE_SHOWN_DAYS), today + dt.timedelta(days=days)
    out = [
        due
        for recurrence in stored(finance)
        if recurrence.situation == ACTIVE and not recurrence.inflow
        for due in occurrences(recurrence, history, today, finance.runtime.holidays)
        if due.state != PAID and since <= due.expected <= until
    ]
    return sorted(out, key=lambda d: (d.expected, d.recurrence.name))


def monthly_task(tasks, today: dt.date) -> str:
    """The one reminder to pay or schedule the month's bills: its path, made if missing."""
    found = tasks.db.query_one(
        "SELECT path FROM tasks WHERE title = ? AND status IN ('aberta', 'aguardando')",
        (TASK_TITLE,),
    )
    if found:
        return found["path"]
    first = day_in_month(add_months(f"{today:%Y-%m}", 0 if today.day == 1 else 1), 1)
    return tasks.create(
        TASK_TITLE,
        actor="app",
        when=first,
        remind_at="09:00",
        repeat="FREQ=MONTHLY;BYMONTHDAY=1",
    ).path


def _new_from_row(finance: FinanceService, transaction_id: str) -> Suggestion:
    row = view(finance._row(transaction_id))
    if row.get("parte_de"):  # the bank paid it whole
        row = view(finance._row(row["parte_de"]))
    key, day = paid_to(row), _date(row.get("data"))
    if not key or not day or not _repeats(row):
        raise FinanceError("este lançamento não diz quem recebeu, ou é parcela ou fatura")
    cents = abs(row["centavos"])
    return Suggestion(
        id="",
        name=row["titulo"] or "Sem descrição",
        account=row["conta"],
        key=key,
        period=MONTHLY,
        day=day.day,
        month=day.month,
        low=round(cents * (1 - SLACK)),
        high=round(cents * (1 + SLACK)),
        category=str(row.get("categoria") or ""),
        last=day,
        count=1,
    )


def save(
    finance: FinanceService,
    *,
    who: str,
    approval: str | None = None,
    recurrence_id: str | None = None,
    suggestion_id: str | None = None,
    transaction_id: str | None = None,
    name: str | None = None,
    period: str | None = None,
    day: int | None = None,
    month: int | None = None,
    low: int | None = None,
    high: int | None = None,
    category: str | None = None,
    situation: str | None = None,
) -> Recurrence:
    """Confirm a suggestion or a transaction as a recurrence, ignore a suggestion, or change
    one that exists. Only the owner decides, in the app or by approving it to an AI."""
    finance.require()
    words = decider(who, approval)
    if sum(map(bool, (recurrence_id, suggestion_id, transaction_id))) != 1:
        raise FinanceError("diga uma recorrência, uma sugestão ou um lançamento")
    if period is not None and period not in PERIODS:
        raise FinanceError("periodicidade: mensal ou anual")
    if situation is not None and situation not in SITUATIONS:
        raise FinanceError("situação: " + ", ".join(SITUATIONS))
    if day is not None and not 1 <= day <= 31:
        raise FinanceError("o dia deve ser de 1 a 31")
    if month is not None and not 1 <= month <= 12:
        raise FinanceError("o mês deve ser de 1 a 12")
    if category:
        finance.check_category(category)
    if name is not None:
        name = plain_text(name, 80)
        if not name:
            raise FinanceError("a recorrência precisa de um nome")
    with finance.lock:
        if recurrence_id:
            current = get(finance, recurrence_id)
        else:
            if suggestion_id:
                base = next((s for s in suggested(finance) if s.id == suggestion_id), None)
                if base is None:
                    raise FinanceError("a sugestão não existe mais; veja a lista de novo")
            else:
                base = _new_from_row(finance, transaction_id)
            same = [r for r in stored(finance) if r.account == base.account and r.key == base.key]
            if same and same[0].situation != IGNORED:
                raise FinanceError(f"já existe a recorrência '{same[0].name}'")
            current = Recurrence(
                id=same[0].id if same else "",
                name=base.name,
                account=base.account,
                inflow=base.key[2],
                period=base.period,
                day=base.day,
                month=base.month,
                low=base.low,
                high=base.high,
                category=base.category,
                description=base.key[0],
                party=base.key[1],
                since=f"{finance.today():%Y-%m}",
                path=same[0].path if same else "",
            )
            current.situation = ACTIVE
        for field_, value in (
            ("name", name),
            ("period", period),
            ("day", day),
            ("month", month),
            ("low", low),
            ("high", high),
            ("category", category),
            ("situation", situation),
        ):
            if value is not None:
                setattr(current, field_, value)
        if not 0 < current.low <= current.high:
            raise FinanceError("a faixa de valor precisa de um mínimo e um máximo maiores que zero")
        if current.period == YEARLY and not current.month:
            raise FinanceError("uma recorrência anual precisa do mês")
        _write(finance, current, who, words)
        return get(finance, current.id)


def _write(finance: FinanceService, item: Recurrence, who: str, words: str) -> None:
    if not item.id:
        taken = {r.id for r in stored(finance)}
        base = slug(item.name) or "recorrencia"
        item.id, n = base, 2
        while item.id in taken:
            item.id, n = f"{base}-{n}", n + 1
    values = {
        "tipo": "recorrencia",
        "id": item.id,
        "nome": item.name,
        "situacao": item.situation,
        "conta": item.account,
        "sentido": "entrada" if item.inflow else "saida",
        "periodicidade": item.period,
        "dia": item.day,
        "mes": item.month if item.period == YEARLY else None,
        "valor_min": money.to_stored(item.low),
        "valor_max": money.to_stored(item.high),
        "categoria": item.category,
        "descricao": item.description,
        "contraparte": item.party,
        "desde": item.since,
        "decidido_por": who,
        "decidido_em": finance.stamp(),
        "aprovacao": words,
    }

    def transform(text: str) -> str:
        doc = Document.parse(text)
        try:
            current = doc.data()
            for key, value in values.items():
                if value is not None or current.get(key) is not None:
                    doc.set(key, "" if value is None else value, current=current)
        except FrontmatterError as exc:
            raise FinanceError(f"{item.path}: {exc}") from None
        return doc.render()

    actor = audit_actor(who)
    try:
        if item.path:
            finance.vault.update_text(
                item.path, transform, actor=actor, action="finance_recurrence", finance=True
            )
            return
        doc = Document(has_frontmatter=True)
        for key, value in values.items():
            if value is not None:
                doc.set(key, value)
        wanted = f"{finance.root}/Recorrências/{safe_filename(item.name)}.md"
        finance.vault.write_text(
            unique_path(wanted, finance.vault.exists),
            doc.render(),
            None,
            actor=actor,
            action="finance_recurrence",
            finance=True,
        )
    except (VersionConflict, AlreadyExists, NotFound):
        raise FinanceError("o arquivo mudou enquanto salvava; tente de novo") from None
