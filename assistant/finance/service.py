"""The finance service: the only writer of finance data, used by web, MCP and sync.

`who` says who decides: "usuario" (the owner, in the app), "regra" or "ia:<connection>".
Only the owner confirms. A rule or an AI only suggests.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any

from ..storage.base import AlreadyExists, NotFound, VersionConflict
from ..vault.frontmatter import Document, FrontmatterError, to_jsonable
from ..vault.paths import finance_data
from ..vault.service import Vault, safe_filename, unique_path
from . import links, looks, money, notes
from .convert import OWN_ACCOUNT
from .derived import LIVE, Derived, account_shown
from .ledger import COLUMNS, Ledger, LedgerError, render, row_version
from .model import (
    ACCOUNT_KINDS,
    ACCOUNT_SIDES,
    BALANCE_COLUMNS,
    CONFIRMED,
    DEFAULT_SPACE,
    NATURES,
    PENDING,
    POSTED,
    REMOVED,
    SLUG,
    STATES,
    SUGGESTED,
    TRANSFER_TYPES,
    FinanceError,
    account_history,
    account_version,
    cycle_month,
    fold,
    parse_date,
    parse_month,
    plain_text,
    slug,
    space_of,
    transaction_problem,
)

USER, RULE = "usuario", "regra"
VIA = "usuario via ia:"
APPROVAL_MAX = 200
NOTE_MAX = 500
LIST_MAX = 500
LINKED = "este lançamento tem vínculo: desfaça o vínculo para mudar a categoria"
SEARCHED = ("descricao_editada", "descricao", "contraparte", "nota")
_KEY = re.compile(r"[a-z0-9]{8,32}")

_IS_CARD = "EXISTS (SELECT 1 FROM finance_accounts a WHERE a.id = t.account AND a.kind = 'cartao')"


def of_side(account_kind: str) -> str:
    """The condition for one of ACCOUNT_SIDES."""
    if account_kind not in ACCOUNT_SIDES:
        raise FinanceError("tipo de conta inválido: use " + ", ".join(ACCOUNT_SIDES))
    return _IS_CARD if account_kind == "credito" else f"NOT {_IS_CARD}"


def is_user(who: str) -> bool:
    """Exact match: a connection's name can't pass for the owner, as it comes after 'ia:'."""
    return who == USER


def decider(who: str, approval: str | None) -> str:
    """The cell that records the approval, after checking that `who` may decide."""
    if is_user(who):
        return ""
    words = plain_text(approval, APPROVAL_MAX)
    if who.startswith(VIA) and len(words) >= 2:
        return words
    raise FinanceError("só o dono decide: no app, ou aprovando na conversa com a IA")


def check_counts(ledger: Ledger, row: dict[str, str]) -> None:
    if row.get("status_banco") == REMOVED:
        raise FinanceError("lançamento removido")
    for other in ledger.rows:
        if other.get("parte_de") == row["id"] and other.get("status_banco") != REMOVED:
            raise FinanceError("lançamento dividido: decida as partes")
        if row.get("parte_de") == other["id"] and other.get("status_banco") == REMOVED:
            raise FinanceError("lançamento removido")


def audit_actor(who: str) -> str:
    return "app" if is_user(who) else who


def new_id() -> str:
    return uuid.uuid4().hex[:16]


class FinanceService:
    def __init__(self, vault: Vault):
        self.vault = vault
        self.db = vault.db
        self.runtime = vault.runtime
        self.lock = threading.RLock()  # one finance write at a time

    # ---- basics --------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self.runtime.config.finance_enabled

    def require(self) -> None:
        if not self.enabled:
            raise FinanceError(
                "o módulo de finanças está desligado: o dono do vault liga com"
                " 'financas: {ativo: true}' em _sistema/config.yaml"
            )

    @property
    def root(self) -> str:
        return self.runtime.config.folder("financas")

    def now(self) -> dt.datetime:
        return dt.datetime.now(self.runtime.tz).replace(tzinfo=None, microsecond=0)

    def today(self) -> dt.date:
        return self.now().date()

    def stamp(self) -> str:
        return self.now().strftime("%Y-%m-%d %H:%M")

    def data_path(self, *parts: str) -> str:
        return "/".join((finance_data(self.runtime.config), *parts))

    def ledger_path(self, day: dt.date) -> str:
        return self.data_path("Lançamentos", f"{day:%Y}", f"{day:%Y-%m}.csv")

    def edit_csv(
        self,
        path: str,
        change: Callable[[Ledger], None],
        *,
        who: str,
        action: str,
        columns: Iterable[str] | None = None,
    ) -> None:
        """Apply `change` to a fresh read of the file, again if the file changed meanwhile.

        With `columns`, a missing file is created with them.
        """

        def transform(text: str) -> str:
            try:
                ledger = Ledger.parse(text)
                change(ledger)
            except LedgerError as exc:
                raise FinanceError(f"{path}: {exc}") from None
            return ledger.text()

        header = render(list(columns)) if columns is not None else None
        with self.lock:
            try:
                self.vault.update_text(
                    path,
                    transform,
                    actor=audit_actor(who),
                    action=action,
                    create=(lambda: header) if header else None,
                    finance=True,
                )
            except (VersionConflict, AlreadyExists):
                raise FinanceError("o arquivo mudou enquanto salvava; tente de novo") from None
            except NotFound:
                raise FinanceError(f"arquivo não encontrado: {path}") from None
            except UnicodeDecodeError:
                raise FinanceError(f"{path}: o arquivo não está em UTF-8") from None

    # ---- accounts ------------------------------------------------------------

    def accounts(self, *, include_inactive: bool = False) -> list[dict[str, Any]]:
        where = "" if include_inactive else " WHERE a.active = 1"
        rows = self.db.query(
            "SELECT a.id, a.name, a.kind, a.space, a.closing_day, a.due_day, a.active,"
            " a.institution, a.initials, a.logo, a.cycles, a.spaces, a.history_error,"
            # An account renewed at the bank has an old item too: the one in use wins.
            " (SELECT i.connector FROM finance_sources s"
            "  JOIN finance_sync_items i ON i.item = s.item"
            "  WHERE s.account = a.id AND s.approved IS NOT NULL AND i.connector IS NOT NULL"
            "  ORDER BY s.active DESC, s.approved DESC LIMIT 1) AS connector,"
            " (SELECT b.cents FROM finance_balances b WHERE b.account = a.id"
            "  ORDER BY b.date DESC, b.rowid DESC LIMIT 1) AS balance,"
            " (SELECT MAX(b.date) FROM finance_balances b WHERE b.account = a.id) AS balance_date"
            f" FROM finance_accounts a{where} ORDER BY a.name"
        )
        return [account_shown(r) for r in rows]

    def account(self, account_id: str) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM finance_accounts WHERE id = ?", (account_id,))
        if row is None:
            raise FinanceError(f"conta não encontrada: {account_id}")
        return account_shown(row)

    def save_account(
        self,
        *,
        who: str,
        account_id: str | None = None,
        name: str | None = None,
        kind: str | None = None,
        space: str | None = None,
        closing_day: int | None = None,
        due_day: int | None = None,
        active: bool | None = None,
        institution: str | None = None,
        initials: str | None = None,
        logo: str | None = None,
        cycle_from: str | None = None,
        remove_cycle: str | None = None,
        space_from: str | None = None,
        remove_space: str | None = None,
        version: str | None = None,
        approval: str | None = None,
    ) -> dict[str, Any]:
        """Create (no id) or change (id) an account. None leaves a field as it is;
        "" clears institution, initials or logo (the bank's own is then used).

        With cycle_from (a month), closing_day and due_day are a cycle from the bill that
        closes in it. With space_from (a date), space is from that day on. Without them
        they are what applied before the first dated change.

        Kind, space and cycles decide dates and totals of rows that exist: only the owner
        changes them, or his approval words with the version that was shown."""
        self.require()
        if approval:  # checked even when nothing needs it: it goes to the audit log as one
            decider(who, approval)
        if logo:
            if not looks.known_logo(logo):
                known = ", ".join((looks.NO_LOGO, *looks.LOGO_IDS))
                raise FinanceError(f"logo desconhecido: use vazio (automático) ou {known}")
            logo = str(logo)
        if initials:
            initials = initials.strip().upper()
            if not looks.INITIALS.fullmatch(initials):
                raise FinanceError("sigla inválida: use 1 ou 2 letras ou números")
        if institution:
            institution = plain_text(institution, 60)
        if kind is not None and kind not in ACCOUNT_KINDS:
            raise FinanceError("tipo inválido: use " + ", ".join(ACCOUNT_KINDS))
        for label, day in (("fechamento", closing_day), ("vencimento", due_day)):
            if day is not None and not 1 <= day <= 31:
                raise FinanceError(f"{label} deve ser um dia de 1 a 31")
        if space is not None and not SLUG.fullmatch(space):
            raise FinanceError("espaço inválido: use letras minúsculas, números e hífen")
        name = plain_text(name, 60) if name is not None else None
        edits: dict[str, tuple[str, dict[str, Any] | None]] = {}  # list -> (desde, entry)
        if cycle_from:
            if not (closing_day and due_day):
                raise FinanceError("um ciclo precisa de fechamento e vencimento")
            since = cycle_month(cycle_from)
            entry = {"desde": since, "fechamento": closing_day, "vencimento": due_day}
            edits["ciclos"] = (since, entry)
            closing_day = due_day = None
        elif remove_cycle:
            edits["ciclos"] = (cycle_month(remove_cycle), None)
        if space_from:
            if not space:
                raise FinanceError("diga qual espaço começa nesta data")
            since = parse_date(space_from, "desde").isoformat()
            edits["espacos"] = (since, {"espaco": space, "desde": since})
            space = None
        elif remove_space:
            edits["espacos"] = (parse_date(remove_space, "desde").isoformat(), None)
        if (cycle_from and remove_cycle) or (space_from and remove_space):
            raise FinanceError("uma mudança datada por vez: salve ou remova")
        if edits and not account_id:
            raise FinanceError("crie a conta antes de datar ciclos e espaços")
        values = {
            "nome": name or None,
            "tipo_conta": kind,
            "espaco": space,
            "fechamento": closing_day,
            "vencimento": due_day,
            "ativa": active,
            "instituicao": institution,
            "sigla": initials,
            "logo": logo,
        }
        with self.lock:
            if account_id:
                path = self.account(account_id)["path"]

                def transform(text: str) -> str:
                    doc = Document.parse(text)
                    try:
                        current = doc.data()
                        before = account_history(to_jsonable(current))
                        for key, value in values.items():
                            # Clearing what isn't there must not add an empty key.
                            if value is not None and (value != "" or current.get(key)):
                                doc.set(key, value, current=current)
                        for key, (since, entry) in edits.items():
                            _put_dated(doc, key, since, entry)
                        after = account_history(to_jsonable(doc.data()))
                    except FrontmatterError as exc:
                        raise FinanceError(f"{path}: {exc}") from None
                    if "ciclos" in edits:
                        if after["kind"] != "cartao":
                            raise FinanceError("só cartão tem ciclo de fatura")
                        if after["cycles"] is None:
                            raise FinanceError(after["history_error"])
                    if "espacos" in edits and after["spaces"] is None:
                        raise FinanceError(after["history_error"])
                    if account_version(after) != account_version(before):
                        self._decide_account(doc, current, before, who, version, approval)
                    return doc.render()

                self.vault.update_text(
                    path, transform, actor=audit_actor(who), action="finance_account", finance=True
                )
            else:
                if not name or not kind:
                    raise FinanceError("conta nova precisa de nome e tipo")
                account_id = self._free_account_id(slug(name) or "conta")
                doc = Document(has_frontmatter=True)
                doc.set("tipo", "conta")
                doc.set("id", account_id)
                values["espaco"] = space or DEFAULT_SPACE
                for key, value in values.items():
                    if value is not None and value != "":
                        doc.set(key, value)
                wanted = f"{self.root}/Contas/{safe_filename(name)}.md"
                path = unique_path(wanted, self.vault.exists)
                self.vault.write_text(
                    path,
                    doc.render(),
                    None,
                    actor=audit_actor(who),
                    action="finance_account",
                    finance=True,
                )
        return self.account(account_id)

    def _decide_account(self, doc, current, before, who, version, approval) -> None:
        """Check who changes what decides dates and totals, and record it in the note."""
        words = decider(who, approval)
        if not version and not is_user(who):
            raise FinanceError("mande a versão da conta que foi mostrada ao dono")
        if version and version != account_version(before):
            raise FinanceError("a conta mudou desde que foi exibida; confira de novo")
        if not is_user(who) or "decidido_por" in current:
            for key, value in (
                ("decidido_por", who),
                ("decidido_em", self.stamp()),
                ("aprovacao", words),
            ):
                doc.set(key, value, current=current)

    def _free_account_id(self, base: str) -> str:
        candidate, n = base, 2
        while self.db.query_one("SELECT 1 FROM finance_accounts WHERE id = ?", (candidate,)):
            candidate, n = f"{base}-{n}", n + 1
        return candidate

    # ---- categories ----------------------------------------------------------

    def categories(self) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT id, label, grp, nature, essential, icon FROM finance_categories"
            " ORDER BY path, position"
        )
        return [dict(r) for r in rows]

    def natures(self) -> dict[str, str]:
        return {r["id"]: r["nature"] for r in self.categories()}

    def bills(self, derived: Derived | None = None) -> list[dict[str, Any]]:
        """Every bill, newest first, with the version to show and the rows linked to pay it."""
        derived = derived or self._derived()
        return [
            {
                **bill,
                "version": links.bill_print(bill),
                "payments": [f.row["id"] for f in derived.links.payments(bill["id"])],
            }
            for bill in derived.all_bills.values()
        ]

    def check_category(self, category_id: str) -> str:
        if not self.db.query_one("SELECT 1 FROM finance_categories WHERE id = ?", (category_id,)):
            raise FinanceError(f"categoria não existe: {category_id}; veja a lista de categorias")
        return category_id

    def save_category(
        self,
        *,
        who: str,
        label: str,
        group: str,
        nature: str | None = None,
        essential: bool | None = None,
        category_id: str | None = None,
        icon: str | None = None,
        approval: str | None = None,
    ) -> dict[str, Any]:
        """nature, essential, icon: None leaves it as it is; icon "" goes back to the
        automatic one. A nature decides totals of rows that exist: only the owner changes
        it, or his approval words."""
        self.require()
        if icon and icon not in looks.CATEGORY_ICONS:
            raise FinanceError("ícone inválido: use " + ", ".join(looks.CATEGORY_ICONS))
        label, group = plain_text(label, 80), plain_text(group, 60)
        if not label or not group:
            raise FinanceError("categoria precisa de nome e grupo")
        if nature is not None and nature not in NATURES:
            raise FinanceError("natureza inválida: use " + ", ".join(NATURES))
        with self.lock:
            if category_id:
                existing = self.db.query_one(
                    "SELECT path, icon, nature, essential FROM finance_categories WHERE id = ?",
                    (category_id,),
                )
                if existing is None:
                    raise FinanceError(f"categoria não existe: {category_id}")
                moves = nature not in (None, existing["nature"]) and not is_user(who)
                approved = who.startswith(VIA) and len(plain_text(approval, APPROVAL_MAX)) >= 2
                if moves and not approved:
                    raise FinanceError(
                        "mudar a natureza mexe nos totais: só com a aprovação do dono"
                    )
                nature = nature or existing["nature"]
                essential = bool(existing["essential"]) if essential is None else essential
                path, adding = existing["path"], False
                if icon == "" and not existing["icon"]:
                    icon = None
            else:
                category_id = f"{slug(group)}.{slug(label)}"
                if not SLUG.fullmatch(category_id):
                    raise FinanceError("nome e grupo precisam de letras ou números")
                if self.db.query_one(
                    "SELECT 1 FROM finance_categories WHERE id = ?", (category_id,)
                ):
                    raise FinanceError(f"categoria já existe: {category_id}")
                first = self.db.query_one("SELECT path FROM finance_categories LIMIT 1")
                path = first["path"] if first else f"{self.root}/Categorias.md"
                adding = True
            item = {
                "id": category_id,
                "grupo": group,
                "nome": label,
                "natureza": nature or "despesa",
                "essencial": bool(essential),
            }
            if icon or (icon == "" and not adding):
                item["icone"] = icon
            self.vault.update_text(
                path,
                lambda text: _put_category(text, item, adding),
                actor=audit_actor(who),
                action="finance_category",
                create=(lambda: "---\ntipo: categorias\ncategorias:\n---\n") if adding else None,
                finance=True,
            )
        return item

    # ---- transactions: reading -----------------------------------------------

    def _derived(self) -> Derived:
        return Derived(self.db, self.runtime.holidays)

    def views(self, rows: Iterable[Any], derived: Derived | None = None) -> list[dict[str, Any]]:
        """Rows as they are shown: with the space, card dates and split that apply today."""
        derived = derived or self._derived()
        out = []
        for row in rows:
            shown = view(row)
            shown.update(derived.dates(row))
            if closing := shown.get("fechamento"):
                try:
                    parse_date(closing)
                except FinanceError:  # typed by hand, and nothing better is known
                    shown["fechamento"] = ""
            shown.update(derived.links.shown(row))
            shown["espaco"] = derived.space(row)
            shown["espaco_conta"] = derived.account_space(row)
            shown["espaco_editado"] = row["space_override"] or ""
            if parent := row["parent"] and derived.parents.get(row["parent"]):
                shown["versao_origem"] = parent["version"]
            out.append(shown)
        return out

    def stored_bills(self, account_id: str) -> dict[str, tuple[dt.date | None, dt.date]]:
        """(closing, due) of each bill the bank ever gave for an account."""
        bills = self._derived().bills.items()
        return {bill: dates for (account, bill), dates in bills if account == account_id}

    def rows_by_state(self) -> dict[str, int]:
        """How many rows that count are in each state, links applied."""
        book = self._derived().links
        rows = self.db.query(f"SELECT t.* FROM finance_transactions t WHERE {LIVE}")
        return dict(Counter(book.state(r) for r in rows))

    def spaces(self, derived: Derived | None = None) -> list[str]:
        """Every space some row is or may be in. The first is the default view: no total
        adds two of them."""
        derived = derived or self._derived()
        found = set()
        for account in derived.accounts.values():
            found.add(account["space"])
            found.update(space for _, space in account["spaces"] or ())
        for row in self.db.query(
            "SELECT DISTINCT t.space_override AS space FROM finance_transactions t"
            f" WHERE t.space_override IS NOT NULL AND {LIVE}"
            " UNION SELECT DISTINCT t.space FROM finance_transactions t"
            f" WHERE t.account NOT IN (SELECT id FROM finance_accounts) AND {LIVE}"
        ):
            found.add(row["space"])
        return sorted(found, key=lambda space: (space != DEFAULT_SPACE, space)) or [DEFAULT_SPACE]

    def _in_space(
        self, rows: list, space: str | None, derived: Derived
    ) -> tuple[list, str, list[str]]:
        """(the rows of that space, the space, every space). None is the default one."""
        spaces = self.spaces(derived)
        if space and space not in spaces:
            raise FinanceError("espaço desconhecido: use " + ", ".join(spaces))
        wanted = space or spaces[0]
        return [r for r in rows if derived.space(r) == wanted], wanted, spaces

    def _row(self, transaction_id: str):
        rows = self.db.query("SELECT * FROM finance_transactions WHERE id = ?", (transaction_id,))
        if not rows:
            raise FinanceError(f"lançamento não encontrado: {transaction_id}")
        return rows[0]

    def transaction(self, transaction_id: str) -> dict[str, Any]:
        return self.views([self._row(transaction_id)])[0]

    def _parts(self, transaction_id: str) -> list:
        return self.db.query(
            "SELECT * FROM finance_transactions"
            " WHERE parent = ? AND COALESCE(bank_status, '') != ? ORDER BY rowid",
            (transaction_id, REMOVED),
        )

    def parts(self, transaction_id: str) -> list[dict[str, Any]]:
        """What replaces the row in totals. Not the parts of a split that was undone."""
        return self.views(self._parts(transaction_id))

    def has_parts(self, transaction_id: str) -> bool:
        return bool(self._parts(transaction_id))

    def transactions(
        self,
        *,
        month: str | None = None,
        account: str | None = None,
        account_kind: str | None = None,
        category: str | None = None,
        state: str | None = None,
        text: str | None = None,
        space: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Rows that count in one space, newest first. category="-" means without category.
        account_kind is one of ACCOUNT_SIDES. space=None is the default one.
        `soma` adds up every row that matched, not only this page."""
        self.require()
        where, params = [LIVE], []
        if month:
            where.append("t.competence = ?")
            params.append(parse_month(month))
        if account:
            where.append("t.account = ?")
            params.append(account)
        if account_kind:
            where.append(of_side(account_kind))
        if state and state not in STATES:
            raise FinanceError("estado inválido: use " + ", ".join(STATES))
        matched = self.db.query(
            f"SELECT t.* FROM finance_transactions t WHERE {' AND '.join(where)}"
            " ORDER BY t.date DESC, t.id",
            tuple(params),
        )
        derived = self._derived()
        found, space, spaces = self._in_space(matched, space, derived)
        book = derived.links  # a link may decide both, so they are filtered here
        if category:
            named = None if category == "-" else category
            found = [r for r in found if (book.category(r) or None) == named]
        if state:
            found = [r for r in found if book.state(r) == state]
        if wanted := " ".join(fold(text).split()):
            # SQLite folds neither accents nor non-ASCII case, so the match happens here.
            found = [r for r in found if wanted in searchable(json.loads(r["data"]))]
        limit, offset = max(1, min(limit, LIST_MAX)), max(0, offset)
        return {
            "total": len(found),
            "offset": offset,
            "soma": sum(r["cents"] for r in found),
            "space": space,
            "spaces": spaces,
            "items": self.views(found[offset : offset + limit], derived),
        }

    def totals(
        self,
        month: str,
        account: str | None = None,
        account_kind: str | None = None,
        *,
        space: str | None = None,
    ) -> dict[str, Any]:
        """One space's totals by nature. Rows without category are shown apart, never guessed."""
        self.require()
        params: list[Any] = [parse_month(month)]
        extra = ""
        if account:
            extra = " AND t.account = ?"
            params.append(account)
        if account_kind:
            extra += f" AND {of_side(account_kind)}"
        every = self.db.query(
            f"SELECT t.* FROM finance_transactions t WHERE {LIVE} AND t.competence = ?{extra}",
            tuple(params),
        )
        derived = self._derived()
        rows, space, spaces = self._in_space(every, space, derived)
        natures = self.natures()
        judged = [(r, derived.links.category(r), derived.links.state(r)) for r in rows]
        out = dict.fromkeys((*NATURES, "sem_categoria_entradas", "sem_categoria_saidas"), 0)
        for row, category, _ in judged:
            key = natures.get(category) or (
                "sem_categoria_entradas" if row["cents"] > 0 else "sem_categoria_saidas"
            )
            out[key] += row["cents"]
        confirmed = sum(1 for _, _, state in judged if state == CONFIRMED)
        return {
            "month": month,
            "space": space,
            "spaces": spaces,
            "cents": out,
            "count": len(rows),
            "suggested": sum(1 for _, _, state in judged if state == SUGGESTED),
            "uncategorized": sum(1 for _, category, _ in judged if not category),
            "reviewed_percent": confirmed * 100 // len(rows) if rows else 100,
        }

    # ---- transactions: writing -----------------------------------------------

    def judgment(self, category: str | None, who: str) -> dict[str, str]:
        """The judgment cells after `who` sets a category."""
        state = (CONFIRMED if is_user(who) else SUGGESTED) if category else PENDING
        return {
            "categoria": category or "",
            "estado": state,
            "decidido_por": who,
            "decidido_em": self.stamp(),
            "pergunta": "",
            "opcoes": "",
            "aprovacao": "",
        }

    def create_transaction(
        self,
        *,
        who: str,
        account: str,
        date: str,
        amount: str,
        description: str,
        category: str | None = None,
        note: str | None = None,
        key: str | None = None,
    ) -> dict[str, Any]:
        """A manual row. amount is signed (negative = outflow). The same `key` never
        creates a second row (double tap, retry)."""
        self.require()
        if key is not None and not _KEY.fullmatch(key):
            raise FinanceError("chave inválida: use 8 a 32 letras minúsculas ou números")
        acc = self.account(account)
        day = parse_date(date)
        cents = _amount(amount)
        description = plain_text(description)
        if not description:
            raise FinanceError("descreva o lançamento")
        if category:
            self.check_category(category)
        with self.lock:
            row_id = key or new_id()
            if key and self.db.query_one("SELECT 1 FROM finance_transactions WHERE id = ?", (key,)):
                existing = self.transaction(key)
                if existing["origem"] != "manual":
                    raise FinanceError("chave já usada por outro lançamento")
                return existing
            row = {
                "id": row_id,
                "conta": account,
                "origem": "manual",
                "data": day.isoformat(),
                "valor": money.to_stored(cents),
                "moeda": "BRL",
                "descricao": description,
                "status_banco": POSTED,
                # Read only when the account's note is gone. Not an override.
                "espaco": space_of(day.isoformat(), acc["space"], acc["spaces"]),
                "nota": plain_text(note, NOTE_MAX),
                **self._dates(acc, day),
                **(self.judgment(category, who) if category else {"estado": PENDING}),
            }
            self.edit_csv(
                self.ledger_path(day),
                lambda ledger: ledger.add(row),
                who=who,
                action="finance_create",
                columns=COLUMNS,
            )
            return self.transaction(row_id)

    def _dates(self, account: dict[str, Any], day: dt.date) -> dict[str, str]:
        closing, cash = None, day
        if account["kind"] == "cartao":
            closing, cash = self._derived().estimate(account, day)
        return {
            "competencia": f"{day:%Y-%m}",
            "fechamento": closing.isoformat() if closing else "",
            "data_caixa": cash.isoformat() if cash else "",
        }

    def update_transaction(
        self,
        transaction_id: str,
        *,
        who: str,
        version: str | None = None,
        date: str | None = None,
        amount: str | None = None,
        description: str | None = None,
        category: str | None = None,
        note: str | None = None,
        display_description: str | None = None,
        remove: bool = False,
    ) -> dict[str, Any]:
        """None leaves a field as it is; category="" clears it. With `version`, refuses
        to change a row that changed since it was read.

        display_description is shown instead of the bank's text, which stays as it is;
        "" brings the original back."""
        self.require()
        with self.lock:
            indexed = self._row(transaction_id)
            facts = [v for v in (date, amount, description) if v is not None]
            if (facts or remove) and indexed["source"] != "manual":
                raise FinanceError(
                    "data, valor e descrição de um lançamento do banco não mudam aqui;"
                    " mude a categoria, a nota ou a descrição exibida"
                )
            if display_description is not None and indexed["source"] == "manual":
                raise FinanceError("lançamento manual: edite a própria descrição")
            if (facts or remove) and self.has_parts(transaction_id):
                raise FinanceError("lançamento dividido: os valores não mudam depois da divisão")
            settled = transaction_id in self._derived().links.settled
            changes: dict[str, str] = {}
            if date is not None:
                day = parse_date(date)
                changes["data"] = day.isoformat()
                if changes["data"] != indexed["date"]:
                    changes.update(self._dates(self.account(indexed["account"]), day))
            if amount is not None:
                changes["valor"] = money.to_stored(_amount(amount))
            if description is not None:
                changes["descricao"] = plain_text(description)
                if not changes["descricao"]:
                    raise FinanceError("descreva o lançamento")
            if note is not None:
                changes["nota"] = plain_text(note, NOTE_MAX)
            if category:
                self.check_category(category)
            if remove:
                changes["status_banco"] = REMOVED

            def change(ledger: Ledger) -> None:
                current = self.fresh(ledger, transaction_id, version)
                final = dict(changes)
                if category is not None and (settled or current.get("vinculo")):
                    raise FinanceError(LINKED)
                confirmed = settled or current.get("estado") == CONFIRMED
                if display_description is not None:
                    shown = plain_text(display_description)
                    if shown == current.get("descricao", ""):
                        shown = ""
                    if shown != current.get("descricao_editada", ""):
                        final["descricao_editada"] = shown
                        final["descricao_editada_por"] = who if shown else ""
                if category is not None:
                    same = category == current.get("categoria", "")
                    # The owner picking the suggested category is a confirmation.
                    if not same or (is_user(who) and category and not confirmed):
                        final.update(self.judgment(category or None, who))
                protected = [k for k, v in final.items() if k != "nota" and current.get(k, "") != v]
                if confirmed and protected and not is_user(who):
                    raise FinanceError(
                        "lançamento confirmado: só o dono muda, no app ou aprovando a mudança"
                    )
                ledger.update(transaction_id, final)

            self.edit_csv(indexed["path"], change, who=who, action="finance_update")
            return self.transaction(transaction_id)

    def set_space(
        self,
        transaction_id: str,
        space: str,
        *,
        who: str,
        version: str | None = None,
        approval: str | None = None,
    ) -> dict[str, Any]:
        """The space of one row, whatever its account's. "" goes back to the account's."""
        self.require()
        words = decider(who, approval)
        if not version and not is_user(who):
            raise FinanceError("mande a versão do lançamento que foi mostrada ao dono")
        with self.lock:
            indexed = self._row(transaction_id)
            if indexed["bank_status"] == REMOVED:
                raise FinanceError("lançamento removido")
            if self.has_parts(transaction_id):
                raise FinanceError("lançamento dividido: mude o espaço das partes")
            if space:
                known = {DEFAULT_SPACE, *self.spaces()}
                if space not in known or not SLUG.fullmatch(space):
                    raise FinanceError(
                        "espaço desconhecido: crie o espaço numa conta antes de usar"
                    )
            changes = {
                "espaco_editado": space,
                "espaco_editado_por": who,
                "espaco_aprovacao": words,
            }

            def change(ledger: Ledger) -> None:
                self.fresh(ledger, transaction_id, version)
                ledger.update(transaction_id, changes)

            self.edit_csv(indexed["path"], change, who=who, action="finance_space")
            return self.transaction(transaction_id)

    def fresh(self, ledger: Ledger, transaction_id: str, version: str | None) -> dict[str, str]:
        """The row as it is in the file now, refused if it isn't the version that was seen."""
        current = ledger.get(transaction_id)
        if current is None or transaction_problem(current):
            raise FinanceError("lançamento não está mais válido no arquivo")
        if version and row_version(current) != version:
            raise FinanceError("o lançamento mudou desde que foi exibido; confira de novo")
        return current

    def split_transaction(
        self,
        transaction_id: str,
        parts: list[dict[str, Any]],
        *,
        who: str,
        version: str | None = None,
    ) -> list[dict[str, Any]]:
        """Replace a row in the totals by parts that add up to it exactly."""
        self.require()
        if not 2 <= len(parts) <= 20:
            raise FinanceError("divida em 2 a 20 partes")
        parsed = []
        for part in parts:
            category = part.get("category") or None
            if category:
                self.check_category(category)
            cents = _amount(part.get("amount", ""))
            parsed.append((cents, category, plain_text(part.get("note"), NOTE_MAX)))
        with self.lock:
            indexed = self._row(transaction_id)
            if indexed["parent"] or self.has_parts(transaction_id):
                raise FinanceError("este lançamento já faz parte de uma divisão")
            if indexed["bank_status"] == REMOVED:
                raise FinanceError("lançamento removido")
            ids = [new_id() for _ in parsed]
            settled = transaction_id in self._derived().links.settled

            def change(ledger: Ledger) -> None:
                current = self.fresh(ledger, transaction_id, version)
                confirmed = settled or current.get("estado") == CONFIRMED
                if confirmed and not is_user(who):
                    raise FinanceError("lançamento confirmado: só o dono pode dividir")
                total = money.parse_stored(current["valor"])
                if sum(c for c, _, _ in parsed) != total:
                    raise FinanceError(f"as partes precisam somar {money.to_stored(total)}")
                if any((c > 0) != (total > 0) for c, _, _ in parsed):
                    raise FinanceError("cada parte tem o mesmo sinal do lançamento")
                for row_id, (cents, category, note) in zip(ids, parsed, strict=True):
                    row = {
                        **current,
                        **{k: "" for k in links.CELLS if current.get(k)},
                        "id": row_id,
                        "origem": "divisao",
                        "id_externo": "",
                        "ids_anteriores": "",
                        "valor_original": "",
                        "saldo_apos": "",
                        "fatura": "",
                        "alerta": "",
                        "valor": money.to_stored(cents),
                        "parte_de": transaction_id,
                        "nota": note,
                        **self.judgment(category, who),
                    }
                    ledger.add(row)

            self.edit_csv(indexed["path"], change, who=who, action="finance_split")
            return [self.transaction(i) for i in ids]

    def undo_split(
        self,
        transaction_id: str,
        items: list[dict[str, str]],
        *,
        who: str,
        approval: str | None = None,
    ) -> dict[str, Any]:
        """The row counts again and its parts stay in the file, as removed.

        `items` are the row and every part, each with the version that was shown: all of
        it is undone, or nothing is."""
        self.require()
        words = decider(who, approval)
        if any(not i.get("id") or not i.get("version") for i in items):
            raise FinanceError("cada lançamento precisa de id e versão")
        seen = {i["id"]: i["version"] for i in items}
        with self.lock:
            indexed = self._row(transaction_id)
            parts = self._parts(transaction_id)
            if not parts:
                raise FinanceError("este lançamento não está dividido")
            if indexed["bank_status"] == REMOVED:
                raise FinanceError("lançamento removido")
            ids = {p["id"] for p in parts}
            if len(seen) != len(items) or set(seen) != {transaction_id, *ids}:
                raise FinanceError(
                    f"envie o lançamento dividido e as {len(ids)} partes, com as versões"
                )
            if any(p["path"] != indexed["path"] for p in parts):
                raise FinanceError("as partes estão em outro arquivo: junte-as no mesmo mês")
            stamp = self.stamp()

            def change(ledger: Ledger) -> None:
                now = {
                    r["id"]
                    for r in ledger.rows
                    if r.get("parte_de") == transaction_id and r.get("status_banco") != REMOVED
                }
                if now != ids:
                    raise FinanceError("a divisão mudou desde que foi exibida; confira de novo")
                rows = {row_id: self.fresh(ledger, row_id, v) for row_id, v in seen.items()}
                for row_id in sorted(ids):
                    ledger.update(
                        row_id,
                        {
                            "status_banco": REMOVED,
                            "desfeita_por": who,
                            "desfeita_em": stamp,
                            "desfeita_aprovacao": words,
                        },
                    )
                parent = rows[transaction_id]
                if parent.get("alerta") == "valor_alterado_dividido":
                    changed = "valor_alterado" if parent.get("estado") == CONFIRMED else ""
                    ledger.update(transaction_id, {"alerta": changed})

            self.edit_csv(indexed["path"], change, who=who, action="finance_undo_split")
            return self.transaction(transaction_id)

    # ---- balances ------------------------------------------------------------

    def record_balance(
        self, *, who: str, account: str, amount: str, date: str | None = None
    ) -> dict[str, Any]:
        self.require()
        self.account(account)
        day = parse_date(date) if date else self.today()
        cents = _amount(amount, zero=True)
        row = {
            "id": f"{account}_{day.isoformat()}_manual",
            "conta": account,
            "data": day.isoformat(),
            "valor": money.to_stored(cents),
            "origem": "manual",
        }

        def change(ledger: Ledger) -> None:
            if ledger.get(row["id"]):
                ledger.update(row["id"], row)
            else:
                ledger.add(row)

        self.edit_csv(
            self.data_path("Saldos", f"{day:%Y}.csv"),
            change,
            who=who,
            action="finance_balance",
            columns=BALANCE_COLUMNS,
        )
        return {"account": account, "date": row["data"], "amount": row["valor"]}


def title(cells: dict[str, str]) -> str:
    """How to call a row: the owner's words, else who was paid by transfer, else the bank's."""
    if edited := cells.get("descricao_editada"):
        return edited
    party = cells.get("contraparte") or ""
    if cells.get("tipo_banco") in TRANSFER_TYPES and party and not party.startswith(OWN_ACCOUNT):
        return party
    return cells.get("descricao") or ""


def searchable(cells: dict[str, str]) -> str:
    return "\n".join(" ".join(fold(cells.get(key)).split()) for key in SEARCHED)


def view(row) -> dict[str, Any]:
    """An indexed row as the ledger's cells, plus what is derived from them."""
    cells = json.loads(row["data"])
    return {
        **cells,
        "competencia": row["competence"],
        "estado": row["state"],
        "centavos": row["cents"],
        "versao": row["version"],
        "titulo": title(cells),
    }


def _amount(text: object, *, zero: bool = False) -> int:
    try:
        cents = money.parse_input(str(text))
    except money.MoneyError as exc:
        raise FinanceError(str(exc)) from None
    if cents == 0 and not zero:
        raise FinanceError("o valor não pode ser zero")
    return cents


def _put_dated(doc: Document, key: str, since: str, entry: dict[str, Any] | None) -> None:
    """Add, change or take out the entry of `ciclos` or `espacos` that starts at `since`."""
    read = cycle_month if key == "ciclos" else lambda value: parse_date(value).isoformat()

    def matches(item: object) -> bool:
        try:
            return isinstance(item, dict) and read(item.get("desde")) == since
        except FinanceError:
            return False

    current = to_jsonable(doc.data()).get(key)
    if current is not None and not isinstance(current, list):
        raise FinanceError(f"'{key}' inválido: edite no Obsidian")
    exists = any(matches(item) for item in current or ())
    if entry is None and not exists:
        raise FinanceError("não há mudança nessa data")
    notes.edit_list(doc, key, matches, entry, adding=not exists)


def _put_category(text: str, item: dict[str, Any], adding: bool) -> str:
    """Add or change one `- {...}` line of `categorias`, leaving the others untouched."""
    doc = Document.parse(text)
    try:
        doc.data()
    except FrontmatterError as exc:
        raise FinanceError(f"Categorias: {exc}") from None
    same = item["id"]
    notes.edit_list(doc, "categorias", lambda c: str(c.get("id")) == same, item, adding=adding)
    return doc.render()
