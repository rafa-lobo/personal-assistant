"""Pluggy sync: read everything, validate, match, then merge.

It writes bank facts only, and only for accounts the owner confirmed. A failed or
incomplete read changes nothing in that account.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import threading
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..storage.base import StorageError
from . import convert, money
from .indexing import data_kind
from .ledger import COLUMNS, Ledger, LedgerError
from .matching import match
from .model import (
    BALANCE_COLUMNS,
    BILL_COLUMNS,
    CONFIRMED,
    HISTORY,
    PENDING,
    REMOVED,
    SOURCE_COLUMNS,
    FinanceError,
    bank_text,
    parse_date,
    space_of,
)
from .pluggy import PluggyClient, PluggyError
from .review import FinanceReview
from .service import RULE, FinanceService, is_user

log = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parents[2]
EVERY = dt.timedelta(hours=6)
WINDOW_DAYS = 365
# Rows near the far edge of the bank's window leave it by age: that is not a deletion.
EDGE_DAYS = 10
HOLD_ROWS, HOLD_PERCENT = 10, 20
BILL_FILE_COLUMNS = (*BILL_COLUMNS, "soma_itens", "pagamentos", "encargos")


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _code(value: Any) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Z_]{1,60}", value) else "?"


def _connector(item: dict[str, Any]) -> str | None:
    connector = item.get("connector")
    number = connector.get("id") if isinstance(connector, dict) else None
    return str(number) if type(number) is int and 0 < number < 10**6 else None


def vault_in_repository(settings) -> bool:
    """A local vault inside this (public) repository, like the example one."""
    if settings.storage != "local":
        return False
    vault = Path(settings.local_vault_path).resolve()
    return vault.is_relative_to(APP_DIR)


class FinanceSync:
    def __init__(
        self,
        finance: FinanceService,
        settings,
        *,
        refresh: Callable[[], Any],
        transport=None,
    ):
        self.finance = finance
        self.review = FinanceReview(finance)
        self.db = finance.db
        self.settings = settings
        self.refresh = refresh
        self.transport = transport
        self._running = threading.Lock()
        self.batch_lock = threading.Lock()

    # ---- state ---------------------------------------------------------------

    @property
    def item_ids(self) -> list[str]:
        ids = re.split(r"[,\s]+", self.settings.pluggy_item_ids.strip())
        return list(dict.fromkeys(i for i in ids if i))

    def blocked(self) -> str | None:
        """Why no bank sync may run, or None."""
        if not self.finance.enabled:
            return "o módulo de finanças está desligado"
        s = self.settings
        if not (s.pluggy_client_id and s.pluggy_client_secret and self.item_ids):
            return (
                "faltam PLUGGY_CLIENT_ID, PLUGGY_CLIENT_SECRET ou PLUGGY_ITEM_IDS"
                " no ambiente da app"
            )
        if vault_in_repository(s):
            return (
                "o vault local fica dentro do repositório público: dados bancários reais"
                " não podem ser gravados nele"
            )
        return None

    def status(self) -> dict[str, Any]:
        run = self.db.query_one("SELECT * FROM finance_sync_run WHERE id = 1")
        accounts = self.db.query(
            "SELECT a.id, a.item, a.kind, a.name, a.last_success, a.error, a.held, s.account,"
            " s.since, COALESCE(s.active, 0) AS active, COALESCE(s.proposed, 0) AS proposed"
            " FROM finance_sync_accounts a LEFT JOIN finance_sources s ON s.id = a.id"
            " ORDER BY a.item, a.kind, a.name"
        )
        bills = self.db.query(
            "SELECT id, account, due, cents, items FROM finance_bills ORDER BY due DESC, account"
            " LIMIT 48"
        )
        items = self.db.query(
            "SELECT item, checked_at, status, updated_at, error FROM finance_sync_items"
        )
        configured = set(self.item_ids)
        return {
            "blocked": self.blocked(),
            "last_attempt": run["attempted_at"] if run else None,
            "last_finished": run["finished_at"] if run else None,
            "error": run["error"] if run else None,
            "items": [dict(i) for i in items if i["item"] in configured],
            "accounts": [dict(a) for a in accounts],
            "bills": [
                {
                    **dict(b),
                    "difference": None if b["items"] is None else b["cents"] - b["items"],
                }
                for b in bills
            ],
        }

    def problems(self) -> list[str]:
        """What to show in Atenção. Never ids or amounts."""
        if not self.finance.enabled:
            return []
        out = []
        run = self.db.query_one("SELECT error FROM finance_sync_run WHERE id = 1")
        if run and run["error"]:
            out.append(run["error"])
        configured = set(self.item_ids)
        for row in self.db.query("SELECT item, error FROM finance_sync_items"):
            if row["error"] and row["item"] in configured:
                out.append(row["error"])
        rows = self.db.query(
            "SELECT a.name, a.error, a.held FROM finance_sync_accounts a"
            " JOIN finance_sources s ON s.id = a.id AND s.active = 1"
        )
        for row in rows:
            if row["error"]:
                out.append(f"{row['name']}: {row['error']}")
            if row["held"]:
                out.append(
                    f"{row['name']}: {row['held']} lançamentos sumiram do banco e esperam"
                    " sua revisão em Finanças > Conexões"
                )
        return out

    # ---- mapping -------------------------------------------------------------

    def map_account(
        self,
        source: str,
        *,
        who: str,
        account: str,
        since: str | None = None,
        active: bool = True,
    ) -> dict[str, Any]:
        """Only the owner connects a bank account. From an AI this is a proposal, which
        imports nothing until the owner confirms it in the app."""
        self.finance.require()
        found = self.db.query_one("SELECT * FROM finance_sync_accounts WHERE id = ?", (source,))
        if found is None:
            raise FinanceError("conta do banco não encontrada: busque as contas primeiro")
        target = self.finance.account(account)
        if (found["kind"] == "CREDIT") != (target["kind"] == "cartao"):
            raise FinanceError("cartão do banco liga só a conta do tipo cartao, e vice-versa")
        start = parse_date(since, "desde") if since else self.default_start()
        owner = is_user(who)
        current = self.db.query_one("SELECT active FROM finance_sources WHERE id = ?", (source,))
        if not owner and current and current["active"]:
            raise FinanceError("esta conta já está ligada: só o dono muda, no app")
        state = "proposta" if not owner else ("sim" if active else "nao")
        row = {
            "id": source,
            "conta": account,
            "item": found["item"],
            "desde": start.isoformat(),
            "ativa": state,
            "aprovado_por": who if owner else "",
            "aprovado_em": self.finance.today().isoformat() if owner else "",
        }

        def change(ledger: Ledger) -> None:
            old = ledger.get(source)
            new = dict(row)
            if old and old.get("ativa") == "sim":
                if not owner:
                    raise FinanceError("esta conta já está ligada: só o dono muda, no app")
                new["aprovado_em"] = old.get("aprovado_em") or new["aprovado_em"]
            if old:
                ledger.update(source, new)
            else:
                ledger.add(new)
            if state == "sim":  # re-authorization brings new ids: one source per account
                for other in ledger.rows:
                    if (
                        other["id"] != source
                        and other.get("conta") == account
                        and other.get("ativa") == "sim"
                    ):
                        ledger.update(other["id"], {"ativa": "nao"})

        self.finance.edit_csv(
            self.finance.data_path("Conexões.csv"),
            change,
            who=who,
            action="finance_connect",
            columns=SOURCE_COLUMNS,
        )
        return {"source": source, "account": account, "since": row["desde"], "state": state}

    def default_start(self) -> dt.date:
        start = self.finance.runtime.config.data["financas"]["inicio"]
        if start:
            return parse_date(start, "financas.inicio")
        return self.finance.today() - dt.timedelta(days=WINDOW_DAYS)

    # ---- running -------------------------------------------------------------

    def run_if_due(self) -> None:
        """Called by the scheduler."""
        try:
            if self.blocked() or not self.db.query_one(
                "SELECT 1 FROM finance_sources WHERE active = 1"
            ):
                return
            row = self.db.query_one("SELECT attempted_at FROM finance_sync_run WHERE id = 1")
            if row and row["attempted_at"]:
                last = dt.datetime.fromisoformat(row["attempted_at"])
                if dt.datetime.now(dt.UTC) - last < EVERY:
                    return
            self.run()
        except Exception as exc:  # keep the scheduler alive, and no data in logs
            log.error("finance sync failed: %s", type(exc).__name__)

    def discover(self) -> dict[str, Any]:
        """List the bank's accounts. Writes nothing to the vault."""
        return self._execute(import_rows=False)

    def run(self, *, accept_removals: str | None = None) -> dict[str, Any]:
        if not self.batch_lock.acquire(blocking=False):
            raise FinanceError("sincronização ou leitura da base financeira em andamento")
        try:
            result = self._execute(import_rows=True, accept=accept_removals)
            try:
                self.review.refresh_suggestions()
            except (FinanceError, StorageError) as exc:  # what was imported stays
                log.warning("cannot suggest after the sync: %s", type(exc).__name__)
            return result
        finally:
            self.batch_lock.release()

    def _execute(self, *, import_rows: bool, accept: str | None = None) -> dict[str, Any]:
        if reason := self.blocked():
            raise FinanceError(reason)
        if not self._running.acquire(blocking=False):
            raise FinanceError("uma sincronização com o banco já está rodando")
        result: dict[str, Any] = {"added": 0, "changed": 0, "removed": 0, "held": 0, "errors": []}
        client = PluggyClient(
            self.settings.pluggy_client_id,
            self.settings.pluggy_client_secret,
            transport=self.transport,
        )
        problem = None
        try:
            if import_rows:
                self.db.execute(
                    "INSERT INTO finance_sync_run (id, attempted_at) VALUES (1, ?)"
                    " ON CONFLICT(id) DO UPDATE SET attempted_at = excluded.attempted_at",
                    (_utc_now(),),
                )
                self.refresh()  # hand edits in the vault count before matching
            for item in self.item_ids:
                self._item(client, item, import_rows, accept, result)
        except (FinanceError, StorageError) as exc:
            problem = str(exc)
        except Exception as exc:
            problem = f"falha inesperada na sincronização do banco ({type(exc).__name__})"
            log.error("finance sync failed: %s", type(exc).__name__)
        finally:
            client.close()
            self._running.release()
        if import_rows:
            self.db.execute(
                "UPDATE finance_sync_run SET finished_at = ?, error = ? WHERE id = 1",
                (_utc_now(), problem),
            )
        if problem:
            result["errors"].append(problem)
        return result

    def _item(self, client, item_id: str, import_rows: bool, accept, result) -> None:
        status, refreshed, error, accounts = None, None, None, []
        connector = None
        try:
            item = client.item(item_id)
            connector = _connector(item)
            status = _code(item.get("status"))
            execution = _code(item.get("executionStatus"))
            refreshed = str(item.get("lastUpdatedAt") or "")[:30] or None
            if (status, execution) != ("UPDATED", "SUCCESS"):
                error = f"conexão com o banco não está em dia ({status}/{execution})"
                if "AUTHORIZATION" in execution or status == "LOGIN_ERROR":
                    error += ": renove a autorização no Meu Pluggy"
            else:
                accounts = client.accounts(item_id)
        except PluggyError as exc:
            error = str(exc)
        expected = self.db.query(
            "SELECT * FROM finance_sources WHERE item = ? AND active = 1", (item_id,)
        )
        if not error and not accounts and expected:
            error = "o banco devolveu nenhuma conta: nada foi alterado"
        self.db.execute(
            "INSERT INTO finance_sync_items (item, checked_at, status, updated_at, error,"
            " connector) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(item) DO UPDATE SET"
            " checked_at = excluded.checked_at, status = excluded.status,"
            " updated_at = excluded.updated_at, error = excluded.error,"
            " connector = COALESCE(excluded.connector, connector)",
            (item_id, _utc_now(), status, refreshed, error, connector),
        )
        if error:
            result["errors"].append(error)
            return
        by_id = {}
        for account in accounts:
            source, kind = account.get("id"), account.get("type")
            if not isinstance(source, str) or kind not in ("BANK", "CREDIT"):
                continue
            by_id[source] = account
            name = bank_text(account.get("marketingName") or account.get("name")) or "Conta"
            self.db.execute(
                "INSERT INTO finance_sync_accounts (id, item, kind, name) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET item = excluded.item, kind = excluded.kind,"
                " name = excluded.name",
                (source, item_id, kind, name),
            )
        if not import_rows:
            return
        own = {convert.digits(a.get("taxNumber")) for a in accounts} - {""}
        for mapping in expected:
            outcome, failure = None, None
            try:
                if mapping["id"] not in by_id:
                    raise FinanceError("a conta não veio do banco: se reautorizou, ligue a nova")
                outcome = self._account(
                    client,
                    dict(mapping),
                    by_id[mapping["id"]],
                    own,
                    refreshed or "",
                    accept == mapping["id"],
                )
            except (PluggyError, FinanceError, StorageError) as exc:
                failure = str(exc)
            except Exception as exc:  # one account never stops the others
                failure = f"resposta inesperada do banco ({type(exc).__name__})"
            if outcome is None:
                result["errors"].append(failure)
                self.db.execute(
                    "UPDATE finance_sync_accounts SET error = ? WHERE id = ?",
                    (failure, mapping["id"]),
                )
                continue
            for key, value in outcome.items():
                result[key] += value
            self.db.execute(
                "UPDATE finance_sync_accounts SET error = NULL, held = ?, last_success = ?"
                " WHERE id = ?",
                (outcome["held"], _utc_now(), mapping["id"]),
            )

    # ---- one account ---------------------------------------------------------

    def _account(
        self,
        client: PluggyClient,
        mapping: dict[str, Any],
        raw_account: dict[str, Any],
        own: set[str],
        refreshed: str,
        accept: bool,
    ) -> dict[str, int]:
        account = self.finance.account(mapping["account"])
        source, card = mapping["id"], raw_account["type"] == "CREDIT"
        if card != (account["kind"] == "cartao"):
            raise FinanceError("o tipo da conta não bate com o do banco")
        if raw_account.get("currencyCode", "BRL") != "BRL":
            raise FinanceError("conta em moeda estrangeira não é suportada")
        # Everything is read and validated before the first write.
        raw_transactions = client.transactions(source)
        raw_bills = client.bills(source) if card else []
        bills = {convert.external_id(b.get("id")): b for b in raw_bills}
        stored = self.finance.stored_bills(account["id"]) if card else {}
        business_day = self.finance.runtime.holidays.next_business_day
        incoming = [
            convert.transaction(
                raw,
                card=card,
                account=account,
                bills=bills,
                own_documents=own,
                stored_bills=stored,
                business_day=business_day,
            )
            for raw in raw_transactions
        ]
        if len({n.external_id for n in incoming}) != len(incoming):
            raise FinanceError("o banco repetiu ids de lançamentos: nada foi alterado")
        bill_rows = self._bill_rows(account, bills, incoming)
        balance = self._balance_row(account, raw_account, card)
        with self.finance.lock:
            approved = self.db.query_one(
                "SELECT * FROM finance_sources WHERE id = ? AND active = 1", (source,)
            )
            if approved is None or approved["account"] != account["id"]:
                raise FinanceError("a ligação da conta mudou durante a sincronização")
            return self._merge(
                dict(approved), account, incoming, bill_rows, balance, refreshed, accept
            )

    def _ledgers(self) -> dict[str, Ledger]:
        """Fresh from storage: matching on a stale or partial ledger would duplicate rows."""
        out = {}
        runtime = self.finance.runtime
        for row in self.db.query("SELECT path FROM files WHERE is_text = 1"):
            path = row["path"]
            if data_kind(path, runtime) != "transactions":
                continue
            try:
                ledger = Ledger.parse(self.finance.vault.read_text(path)[0])
            except (LedgerError, UnicodeDecodeError):
                raise FinanceError(f"corrija {path} antes de sincronizar") from None
            if ledger.problems:
                raise FinanceError(f"corrija as linhas inválidas de {path} antes de sincronizar")
            out[path] = ledger
        return out

    def _merge(
        self, mapping, account, incoming, bill_rows, balance, refreshed: str, accept: bool
    ) -> dict[str, int]:
        source, conta = mapping["id"], account["id"]
        since = parse_date(mapping["since"], "desde")
        approved = parse_date(mapping["approved"], "aprovado_em")
        today = self.finance.today()
        rows, path_of, split = [], {}, set()
        for path, ledger in self._ledgers().items():
            for row in ledger.rows:
                if row.get("parte_de") and row.get("status_banco") != REMOVED:
                    split.add(row["parte_de"])
                if row.get("conta") != conta:
                    continue
                if row["id"] in path_of:
                    raise FinanceError("há lançamentos com id repetido entre arquivos")
                path_of[row["id"]] = path
                rows.append(row)
        live = [r for r in rows if r.get("origem") == "pluggy" and r.get("status_banco") != REMOVED]
        if not incoming and live and not accept:
            return {"added": 0, "changed": 0, "removed": 0, "held": len(live)}

        plan = match(rows, incoming)
        updates: dict[str, list] = defaultdict(list)
        additions: dict[str, list] = defaultdict(list)
        changed = 0
        for row, new in plan.matched:
            cells = _updated_cells(row, new)
            if _changes(row, cells, row["id"] in split):
                updates[path_of[row["id"]]].append((row["id"], cells))
                changed += 1

        review_days = self.finance.runtime.config.data["financas"]["revisao"]["dias"]
        history_before = approved - dt.timedelta(days=review_days)
        added = 0
        for new, maybe_duplicate in plan.added:
            first_month = f"{since:%Y-%m}"
            installment = bool(new.cells["parcelas"])
            if installment and new.cells["competencia"] < first_month:
                continue
            if not installment and new.day < since:
                continue
            row_id = convert.short_hash("pluggy", new.external_id)
            if row_id in path_of:
                row_id = convert.short_hash("pluggy", new.external_id, "novo")
            row = {
                **new.cells,
                "id": row_id,
                "conta": conta,
                "origem": "pluggy",
                # By purchase date: installments still to come of an old purchase are history.
                "lote": HISTORY if new.day < history_before else "",
                "espaco": space_of(new.day.isoformat(), account["space"], account["spaces"]),
                "estado": PENDING,
                "alerta": "possivel_duplicata" if maybe_duplicate else "",
            }
            additions[self.finance.ledger_path(new.day)].append(row)
            added += 1

        removable, held, waiting = self._vanished(
            plan.absent, live, source, since, today, refreshed, accept
        )
        for row in removable:
            updates[path_of[row["id"]]].append((row["id"], {"status_banco": REMOVED}))
        edge = _edge(since, today)
        _add_aged_items(bill_rows, [r for r in plan.absent if not _in_window(r, edge)])

        for path in sorted({*updates, *additions}):
            self._write_rows(path, updates[path], additions[path], split)
        self._write_bills(bill_rows, today)
        self._write_balance(balance, today)
        with self.db.connect() as conn:  # only once every file is written
            conn.execute("DELETE FROM finance_sync_missing WHERE source = ?", (source,))
            conn.executemany(
                "INSERT INTO finance_sync_missing (source, row_id, first_refresh) VALUES (?, ?, ?)",
                [(source, row_id, first) for row_id, first in waiting.items()],
            )
        return {"added": added, "changed": changed, "removed": len(removable), "held": held}

    def _vanished(self, absent, live, source, since, today, refreshed, accept):
        """(to remove now, how many are held, id -> refresh when first seen missing)."""
        edge = _edge(since, today)
        missing = [r for r in absent if _in_window(r, edge)]
        if accept:
            # The owner accepted a number of removals: never take out more than that.
            shown = self.db.query_one(
                "SELECT held FROM finance_sync_accounts WHERE id = ?", (source,)
            )
            if len(missing) <= ((shown and shown["held"]) or 0):
                return missing, 0, {}
            return [], len(missing), {r["id"]: refreshed for r in missing}
        window = sum(1 for r in live if _in_window(r, edge))
        seen = {
            r["row_id"]: r["first_refresh"]
            for r in self.db.query(
                "SELECT row_id, first_refresh FROM finance_sync_missing WHERE source = ?",
                (source,),
            )
        }
        too_many = len(missing) > HOLD_ROWS or len(missing) * 100 > window * HOLD_PERCENT
        waiting = {r["id"]: seen.get(r["id"], refreshed) for r in missing}
        if missing and too_many:
            return [], len(missing), waiting
        remove = [r for r in missing if r["id"] in seen and seen[r["id"]] != refreshed]
        for row in remove:
            del waiting[row["id"]]
        return remove, 0, waiting

    def _write_rows(self, path, updates, additions, split) -> None:
        def change(ledger: Ledger) -> None:
            for row_id, cells in updates:
                current = ledger.get(row_id)
                if current is not None:
                    ledger.update(row_id, _changes(current, cells, row_id in split))
            for row in additions:
                if ledger.get(row["id"]) is None:  # a retry after a half-finished run
                    ledger.add(row)

        self.finance.edit_csv(
            path,
            change,
            who=RULE,
            action="finance_sync",
            columns=COLUMNS if additions else None,
        )

    def _bill_rows(self, account, bills, incoming) -> list[dict[str, str]]:
        items: dict[str, int] = defaultdict(int)
        for new in incoming:
            if new.bill and new.cells["tipo_banco"] != convert.BILL_PAYMENT:
                items[new.bill] -= new.cents
        out = []
        for external, bill in bills.items():
            if bill.get("totalAmountCurrencyCode", "BRL") != "BRL":
                raise FinanceError("fatura em moeda estrangeira não é suportada")
            try:
                total = money.from_number(bill.get("totalAmount"))
            except money.MoneyError:
                raise FinanceError("fatura com valor inválido") from None
            closing = bill.get("billClosingDate")
            out.append(
                {
                    "id": convert.short_hash("fatura", external),
                    "conta": account["id"],
                    "id_externo": external,
                    "vencimento": convert.bank_date(bill.get("dueDate")).isoformat(),
                    "fechamento": convert.bank_date(closing).isoformat() if closing else "",
                    "valor": money.to_stored(total),
                    "soma_itens": money.to_stored(items[external]),
                    **convert.bill_facts(bill),
                }
            )
        return out

    def _write_bills(self, bills: list[dict[str, str]], today: dt.date) -> None:
        # An old bill's items leave the bank's window, so its sum stops being updated.
        frozen = (today - dt.timedelta(days=WINDOW_DAYS - 60)).isoformat()
        by_year = defaultdict(list)
        for bill in bills:
            by_year[bill["vencimento"][:4]].append(bill)
        for year, rows in sorted(by_year.items()):

            def change(ledger: Ledger, rows=rows) -> None:
                for row in rows:
                    old = ledger.get(row["id"])
                    if old is None:
                        ledger.add(row)
                        continue
                    new = dict(row)
                    if row["vencimento"] < frozen and old.get("soma_itens"):
                        del new["soma_itens"]
                    ledger.update(row["id"], new)

            self.finance.edit_csv(
                self.finance.data_path("Faturas", f"{year}.csv"),
                change,
                who=RULE,
                action="finance_sync",
                columns=BILL_FILE_COLUMNS,
            )

    def _balance_row(self, account, raw_account, card: bool) -> dict[str, str]:
        try:
            cents = money.from_number(raw_account.get("balance"))
        except money.MoneyError:
            raise FinanceError("saldo inválido vindo do banco") from None
        day = self.finance.today().isoformat()
        return {
            "id": f"{account['id']}_{day}_pluggy",
            "conta": account["id"],
            "data": day,
            "valor": money.to_stored(-cents if card else cents),  # a card's balance is owed
            "origem": "pluggy",
        }

    def _write_balance(self, row: dict[str, str], today: dt.date) -> None:
        def change(ledger: Ledger) -> None:
            if ledger.get(row["id"]):
                ledger.update(row["id"], row)
            else:
                ledger.add(row)

        self.finance.edit_csv(
            self.finance.data_path("Saldos", f"{today:%Y}.csv"),
            change,
            who=RULE,
            action="finance_sync",
            columns=BALANCE_COLUMNS,
        )


def _edge(since: dt.date, today: dt.date) -> dt.date:
    return max(since, today - dt.timedelta(days=WINDOW_DAYS - EDGE_DAYS))


def _in_window(row: dict[str, str], edge: dt.date) -> bool:
    """Whether the bank should still list the row, so that its absence means a deletion.

    The window goes by the bank's own date. An installment's month says nothing about it:
    a bank may date installments still to come in the month of the purchase.
    """
    try:
        return parse_date(row.get("data_banco") or row.get("data")) >= edge
    except FinanceError:
        return False


def _add_aged_items(bills: list[dict[str, str]], aged: list[dict[str, str]]) -> None:
    """An item that left the window by age is still an item of its bill."""
    by_id = {bill["id_externo"]: bill for bill in bills}
    for row in aged:
        bill = by_id.get(row.get("fatura", ""))
        if bill and row.get("tipo_banco") != convert.BILL_PAYMENT:
            total = money.parse_stored(bill["soma_itens"]) - money.parse_stored(row["valor"])
            bill["soma_itens"] = money.to_stored(total)


def _updated_cells(row: dict[str, str], new: convert.Incoming) -> dict[str, str]:
    cells = dict(new.cells)
    for key in ("fechamento", "data_caixa", "id_banco", "saldo_apos", "hora"):
        if not cells[key]:
            del cells[key]  # knowing less than before doesn't erase what was known
    old = row.get("id_externo")
    if old and old != new.external_id:
        previous = [*row.get("ids_anteriores", "").split(), old]
        cells["ids_anteriores"] = " ".join(
            i for i in dict.fromkeys(previous) if i != new.external_id
        )
    return cells


def _changes(current: dict[str, str], cells: dict[str, str], split: bool) -> dict[str, str]:
    """The cells that differ. Bank cells only: judgment and relations are never here."""
    out = {k: v for k, v in cells.items() if current.get(k, "") != v}
    if "valor" in out and current.get("valor"):
        if split:
            out["alerta"] = "valor_alterado_dividido"
        elif current.get("estado") == CONFIRMED:
            out["alerta"] = "valor_alterado"
    return out
