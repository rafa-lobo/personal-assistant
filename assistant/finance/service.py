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
from collections.abc import Callable, Iterable
from typing import Any

from ..storage.base import AlreadyExists, NotFound, VersionConflict
from ..vault.frontmatter import Document, FrontmatterError, parse_yaml
from ..vault.paths import finance_data
from ..vault.service import Vault, safe_filename, unique_path
from . import looks, money
from .convert import OWN_ACCOUNT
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
    card_dates,
    fold,
    parse_date,
    parse_month,
    plain_text,
    slug,
    transaction_problem,
)

USER, RULE = "usuario", "regra"
NOTE_MAX = 500
LIST_MAX = 500
SEARCHED = ("descricao_editada", "descricao", "contraparte", "nota")
_KEY = re.compile(r"[a-z0-9]{8,32}")

# A row that counts: not removed, not replaced by its split, not part of a removed row.
LIVE = (
    "COALESCE(t.bank_status, '') != 'removido'"
    " AND NOT EXISTS (SELECT 1 FROM finance_transactions c"
    " WHERE c.parent = t.id AND COALESCE(c.bank_status, '') != 'removido')"
    " AND NOT EXISTS (SELECT 1 FROM finance_transactions p"
    " WHERE p.id = t.parent AND p.bank_status = 'removido')"
)
_IS_CARD = "EXISTS (SELECT 1 FROM finance_accounts a WHERE a.id = t.account AND a.kind = 'cartao')"


def of_side(account_kind: str) -> str:
    """The condition for one of ACCOUNT_SIDES."""
    if account_kind not in ACCOUNT_SIDES:
        raise FinanceError("tipo de conta inválido: use " + ", ".join(ACCOUNT_SIDES))
    return _IS_CARD if account_kind == "credito" else f"NOT {_IS_CARD}"


def is_user(who: str) -> bool:
    """Exact match: a connection's name can't pass for the owner, as it comes after 'ia:'."""
    return who == USER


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
            " a.institution, a.initials, a.logo,"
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
        return [dict(r) for r in rows]

    def account(self, account_id: str) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM finance_accounts WHERE id = ?", (account_id,))
        if row is None:
            raise FinanceError(f"conta não encontrada: {account_id}")
        return dict(row)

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
    ) -> dict[str, Any]:
        """Create (no id) or change (id) an account. None leaves a field as it is;
        "" clears institution, initials or logo (the bank's own is then used)."""
        self.require()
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
                    except FrontmatterError as exc:
                        raise FinanceError(f"{path}: {exc}") from None
                    for key, value in values.items():
                        # Clearing what isn't there must not add an empty key.
                        if value is not None and (value != "" or current.get(key)):
                            doc.set(key, value, current=current)
                    return doc.render()

                self.vault.update_text(
                    path, transform, actor=audit_actor(who), action="finance_account"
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
                    path, doc.render(), None, actor=audit_actor(who), action="finance_account"
                )
        return self.account(account_id)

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
        nature: str = "despesa",
        essential: bool = False,
        category_id: str | None = None,
        icon: str | None = None,
    ) -> dict[str, Any]:
        """icon: None leaves it as it is, "" goes back to the automatic one."""
        self.require()
        if icon and icon not in looks.CATEGORY_ICONS:
            raise FinanceError("ícone inválido: use " + ", ".join(looks.CATEGORY_ICONS))
        label, group = plain_text(label, 80), plain_text(group, 60)
        if not label or not group:
            raise FinanceError("categoria precisa de nome e grupo")
        if nature not in NATURES:
            raise FinanceError("natureza inválida: use " + ", ".join(NATURES))
        with self.lock:
            if category_id:
                existing = self.db.query_one(
                    "SELECT path, icon FROM finance_categories WHERE id = ?", (category_id,)
                )
                if existing is None:
                    raise FinanceError(f"categoria não existe: {category_id}")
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
                "natureza": nature,
                "essencial": essential,
            }
            if icon or (icon == "" and not adding):
                item["icone"] = icon
            self.vault.update_text(
                path,
                lambda text: _put_category(text, item, adding),
                actor=audit_actor(who),
                action="finance_category",
                create=(lambda: "---\ntipo: categorias\ncategorias:\n---\n") if adding else None,
            )
        return item

    # ---- transactions: reading -----------------------------------------------

    def _row(self, transaction_id: str):
        rows = self.db.query("SELECT * FROM finance_transactions WHERE id = ?", (transaction_id,))
        if not rows:
            raise FinanceError(f"lançamento não encontrado: {transaction_id}")
        return rows[0]

    def transaction(self, transaction_id: str) -> dict[str, Any]:
        return view(self._row(transaction_id))

    def has_parts(self, transaction_id: str) -> bool:
        row = self.db.query_one(
            "SELECT 1 FROM finance_transactions WHERE parent = ?", (transaction_id,)
        )
        return row is not None

    def transactions(
        self,
        *,
        month: str | None = None,
        account: str | None = None,
        account_kind: str | None = None,
        category: str | None = None,
        state: str | None = None,
        text: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Rows that count, newest first. category="-" means without category.
        account_kind is one of ACCOUNT_SIDES.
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
        if category == "-":
            where.append("t.category IS NULL")
        elif category:
            where.append("t.category = ?")
            params.append(category)
        if state:
            if state not in STATES:
                raise FinanceError("estado inválido: use " + ", ".join(STATES))
            where.append("t.state = ?")
            params.append(state)
        sql = f"FROM finance_transactions t WHERE {' AND '.join(where)}"
        order = "ORDER BY t.date DESC, t.id"
        limit, offset = max(1, min(limit, LIST_MAX)), max(0, offset)
        if wanted := " ".join(fold(text).split()):
            # SQLite folds neither accents nor non-ASCII case, so the match happens here.
            matched = self.db.query(f"SELECT t.* {sql} {order}", tuple(params))
            found = [r for r in matched if wanted in _searchable(json.loads(r["data"]))]
            total, cents = len(found), sum(r["cents"] for r in found)
            rows = found[offset : offset + limit]
        else:
            counted = self.db.query_one(
                f"SELECT COUNT(*) AS n, COALESCE(SUM(t.cents), 0) AS cents {sql}", tuple(params)
            )
            total, cents = counted["n"], counted["cents"]
            rows = self.db.query(
                f"SELECT t.* {sql} {order} LIMIT ? OFFSET ?", (*params, limit, offset)
            )
        return {"total": total, "offset": offset, "soma": cents, "items": [view(r) for r in rows]}

    def totals(
        self, month: str, account: str | None = None, account_kind: str | None = None
    ) -> dict[str, Any]:
        """Totals by nature. Rows without category are shown apart, never guessed."""
        self.require()
        params: list[Any] = [parse_month(month)]
        extra = ""
        if account:
            extra = " AND t.account = ?"
            params.append(account)
        if account_kind:
            extra += f" AND {of_side(account_kind)}"
        rows = self.db.query(
            "SELECT t.cents, t.state, t.category,"
            " (SELECT c.nature FROM finance_categories c WHERE c.id = t.category LIMIT 1) AS nature"
            f" FROM finance_transactions t WHERE {LIVE} AND t.competence = ?{extra}",
            tuple(params),
        )
        out = dict.fromkeys((*NATURES, "sem_categoria_entradas", "sem_categoria_saidas"), 0)
        for row in rows:
            key = row["nature"] or (
                "sem_categoria_entradas" if row["cents"] > 0 else "sem_categoria_saidas"
            )
            out[key] += row["cents"]
        confirmed = sum(1 for r in rows if r["state"] == CONFIRMED)
        return {
            "month": month,
            "cents": out,
            "count": len(rows),
            "suggested": sum(1 for r in rows if r["state"] == SUGGESTED),
            "uncategorized": sum(1 for r in rows if not r["category"]),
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
                "espaco": acc["space"],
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
            closing, cash = card_dates(day, account["closing_day"], account["due_day"])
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
                confirmed = current.get("estado") == CONFIRMED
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

            def change(ledger: Ledger) -> None:
                current = self.fresh(ledger, transaction_id, version)
                if current.get("estado") == CONFIRMED and not is_user(who):
                    raise FinanceError("lançamento confirmado: só o dono pode dividir")
                total = money.parse_stored(current["valor"])
                if sum(c for c, _, _ in parsed) != total:
                    raise FinanceError(f"as partes precisam somar {money.to_stored(total)}")
                if any((c > 0) != (total > 0) for c, _, _ in parsed):
                    raise FinanceError("cada parte tem o mesmo sinal do lançamento")
                for row_id, (cents, category, note) in zip(ids, parsed, strict=True):
                    row = {
                        **current,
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


def _searchable(cells: dict[str, str]) -> str:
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


def _flow(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _put_category(text: str, item: dict[str, Any], adding: bool) -> str:
    """Add or change one `- {...}` line of `categorias`, leaving the others untouched."""
    doc = Document.parse(text)
    try:
        doc.data()
    except FrontmatterError as exc:
        raise FinanceError(f"Categorias: {exc}") from None
    lines = doc.lines
    start = next((i for i, ln in enumerate(lines) if ln.startswith("categorias:")), None)
    if start is None:
        doc.has_frontmatter = True
        lines.append("categorias:")
        start = len(lines) - 1
    elif lines[start].split(":", 1)[1].strip() == "[]":
        lines[start] = "categorias:"
    elif lines[start].split(":", 1)[1].strip():
        raise FinanceError("'categorias' em formato de uma linha: edite no Obsidian")
    last, indent = start, "  "
    for i in range(start + 1, len(lines)):
        line = lines[i]
        stripped = line.lstrip()
        if line and line == stripped and not stripped.startswith(("-", "#")):
            break  # the next key
        if not stripped or stripped.startswith("#"):
            continue
        last = i
        if not stripped.startswith("- "):
            continue
        indent = line[: len(line) - len(stripped)]
        if adding or not stripped.startswith("- {"):
            continue
        try:
            current = parse_yaml(stripped[2:])
        except FrontmatterError:
            continue
        if isinstance(current, dict) and str(current.get("id")) == item["id"]:
            merged = {**current, **item}
            if merged != current:
                body = ", ".join(f"{k}: {_flow(v)}" for k, v in merged.items())
                lines[i] = f"{indent}- {{{body}}}"
            return doc.render()
    if not adding:
        raise FinanceError("categoria escrita em várias linhas: edite no Obsidian")
    body = ", ".join(f"{k}: {_flow(v)}" for k, v in item.items())
    lines.insert(last + 1, f"{indent}- {{{body}}}")
    return doc.render()
