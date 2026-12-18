"""The review queue: rules and AIs suggest, and only the owner's decision confirms.

Every action names the rows and the version of each one as it was shown. A row that
changed meanwhile is refused, and the others in the same batch still go through.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any

from ..storage.base import StorageError
from . import money, purchases, suggest
from .ledger import Ledger, row_version
from .model import (
    CONFIRMED,
    DOUBT,
    HISTORY,
    PENDING,
    REMOVED,
    STATES,
    SUGGESTED,
    FinanceError,
    plain_text,
)
from .service import LIVE, RULE, FinanceService, is_user, view

log = logging.getLogger(__name__)

VIA = "usuario via ia:"
BATCH_MAX = 200
QUESTION_MAX, APPROVAL_MAX = 200, 200
LATEST_READ = 200  # enough rows for a few purchases, installments included
PLACES_KEPT = 100
JUDGMENT = frozenset(
    ["categoria", "estado", "decidido_por", "decidido_em", "pergunta", "opcoes", "aprovacao"]
)
ALERTED = "tem um alerta: confira este lançamento sozinho, no app"

Decide = Callable[[Ledger, dict[str, str], dict[str, Any]], dict[str, str]]
Landed = Callable[[dict[str, str], dict[str, Any]], bool]


def facts(row: dict[str, Any]) -> str:
    """Changes with anything but the judgment, so only a rule's change keeps it."""
    kept = {k: v for k, v in row.items() if k not in JUDGMENT and k != "versao"}
    return row_version(kept)


def decider(who: str, approval: str | None) -> str:
    """The cell that records the approval, after checking that `who` may decide."""
    if is_user(who):
        return ""
    words = plain_text(approval, APPROVAL_MAX)
    if who.startswith(VIA) and len(words) >= 2:
        return words
    raise FinanceError("só o dono confirma: no app, ou aprovando na conversa com a IA")


def check_counts(ledger: Ledger, row: dict[str, str]) -> None:
    if row.get("status_banco") == REMOVED:
        raise FinanceError("lançamento removido")
    for other in ledger.rows:
        if other.get("parte_de") == row["id"] and other.get("status_banco") != REMOVED:
            raise FinanceError("lançamento dividido: decida as partes")
        if row.get("parte_de") == other["id"] and other.get("status_banco") == REMOVED:
            raise FinanceError("lançamento removido")


def check_open(ledger: Ledger, row: dict[str, str]) -> None:
    check_counts(ledger, row)
    if row.get("estado") == CONFIRMED:
        raise FinanceError("já está confirmado")


class FinanceReview:
    def __init__(self, finance: FinanceService):
        self.finance = finance
        self.db = finance.db

    # ---- reading -------------------------------------------------------------

    def counts(self) -> dict[str, int]:
        self.finance.require()
        out = {"recentes": 0, "historico": 0}
        for row in self.db.query(
            "SELECT COALESCE(t.batch, '') = ? AS old, COUNT(*) AS n FROM finance_transactions t"
            f" WHERE {LIVE} AND t.state != ? GROUP BY old",
            (HISTORY, CONFIRMED),
        ):
            out["historico" if row["old"] else "recentes"] = row["n"]
        return out

    def queue(self, *, history: bool = False, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        """A page of `open_rows`."""
        items = self.open_rows(history=history)
        limit, offset = max(1, min(limit, BATCH_MAX)), max(0, offset)
        return {"total": len(items), "offset": offset, "items": items[offset : offset + limit]}

    def open_rows(self, *, history: bool = False) -> list[dict[str, Any]]:
        """Open rows: suggestions, then doubts, then the rest, with a merchant's rows together."""
        self.finance.require()
        rows = self.db.query(
            f"SELECT t.* FROM finance_transactions t WHERE {LIVE} AND t.state != ?"
            f" AND COALESCE(t.batch, '') {'=' if history else '!='} ?"
            " ORDER BY t.date DESC, t.id",
            (CONFIRMED, HISTORY),
        )
        items = [view(r) for r in rows]
        order = {SUGGESTED: 0, DOUBT: 1}
        items.sort(
            key=lambda r: (
                order.get(r["estado"], 2),
                r.get("categoria") or "" if r["estado"] == SUGGESTED else "",
                suggest.words(r.get("descricao")),
                suggest.words(r.get("contraparte")),
            )
        )
        return items

    def to_review(self, *, history: bool = False) -> int:
        """How many decisions wait: a purchase in installments is one."""
        return len(purchases.purchases(self.open_rows(history=history)))

    def preview(self, limit: int = 3) -> dict[str, Any]:
        """For Hoje: the month's totals and the newest purchases waiting for a decision,
        or the latest ones when none waits."""
        today = self.finance.today()
        waiting = purchases.purchases(self.open_rows())
        if waiting:
            found = sorted(waiting, key=lambda p: p[0]["data"], reverse=True)
        else:
            rows = self.db.query(
                f"SELECT t.* FROM finance_transactions t WHERE {LIVE} AND t.date <= ?"
                " ORDER BY t.date DESC, t.id LIMIT ?",
                (today.isoformat(), LATEST_READ),
            )
            found = purchases.purchases([view(r) for r in rows])
        totals = self.finance.totals(f"{today:%Y-%m}")
        return {
            "totals": totals,
            "waiting": len(waiting),
            "flags": len(self.flags()),
            "purchases": found[:limit],
        }

    def flags(self) -> list[dict[str, Any]]:
        """Warnings on rows that aren't in the queue: confirmed, or replaced by their parts."""
        self.finance.require()
        rows = self.db.query(
            "SELECT t.* FROM finance_transactions t"
            " WHERE COALESCE(json_extract(t.data, '$.alerta'), '') != ''"
            " AND COALESCE(t.bank_status, '') != ?"
            " AND (t.state = ? OR EXISTS"
            " (SELECT 1 FROM finance_transactions c WHERE c.parent = t.id))"
            " ORDER BY t.date DESC, t.id",
            (REMOVED, CONFIRMED),
        )
        return [view(r) for r in rows]

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        self.finance.require()
        rows = self.db.query(
            f"SELECT t.* FROM finance_transactions t WHERE {LIVE} AND t.state = ?"
            " AND COALESCE(json_extract(t.data, '$.decidido_em'), '') != ''"
            " ORDER BY json_extract(t.data, '$.decidido_em') DESC, t.id LIMIT ?",
            (CONFIRMED, limit),
        )
        return [view(r) for r in rows]

    def current(self, ids: Iterable[str]) -> dict[str, tuple[dict[str, Any], bool]]:
        """id: (the row as it is now, whether it counts)."""
        self.finance.require()
        wanted = list(dict.fromkeys(ids))
        out = {}
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            marks = ",".join("?" * len(chunk))
            for row in self.db.query(
                f"SELECT t.*, ({LIVE}) AS live FROM finance_transactions t WHERE t.id IN ({marks})",
                tuple(chunk),
            ):
                out[row["id"]] = (view(row), bool(row["live"]))
        return out

    # ---- the place in the queue ----------------------------------------------

    def place(self, token: str) -> tuple[str, set[str]] | None:
        """(the page before, every row shown until it), kept under `token`. A place is
        the rows already seen: rows leave the queue and move in it, so no position holds."""
        row = self.db.query_one(
            "SELECT previous, seen FROM finance_review_pages WHERE token = ?", (token,)
        )
        return (row["previous"], set(json.loads(row["seen"]))) if row else None

    def keep_place(self, previous: str, seen: set[str]) -> str:
        text = json.dumps(sorted(seen))
        token = hashlib.sha256(f"{previous} {text}".encode()).hexdigest()[:16]
        with self.db.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO finance_review_pages (token, previous, seen)"
                " VALUES (?, ?, ?)",
                (token, previous, text),
            )
            conn.execute(
                "DELETE FROM finance_review_pages WHERE rowid NOT IN"
                " (SELECT rowid FROM finance_review_pages ORDER BY rowid DESC LIMIT ?)",
                (PLACES_KEPT,),
            )
        return token

    # ---- deciding ------------------------------------------------------------

    def approve(
        self, items: list[dict[str, str]], *, who: str, approval: str | None = None
    ) -> dict[str, Any]:
        """Confirm suggestions exactly as they were shown: same category and version."""
        words = decider(who, approval)

        def decide(ledger, row, item):
            check_open(ledger, row)
            return self._approved(row, item, who, words)

        return self._decided(self._batch(items, who, "finance_confirm", decide))

    def choose(self, items: list[dict[str, str]], category: str, *, who: str) -> dict[str, Any]:
        """The owner picks the category. A doubt or a warning is decided one at a time."""
        if not is_user(who):
            raise FinanceError("só o dono escolhe e confirma; uma IA sugere")
        self.finance.check_category(category)
        alone = len(items) == 1

        def decide(ledger, row, item):
            check_open(ledger, row)
            if not alone and (row.get("estado") == DOUBT or row.get("alerta")):
                raise FinanceError("dúvidas e alertas são decididos um por um")
            return self._chosen(row, category, who)

        return self._decided(self._batch(items, who, "finance_confirm", decide))

    def confirm(
        self, items: list[dict[str, Any]], *, who: str, alone: bool = False
    ) -> dict[str, Any]:
        """The owner's decisions on Revisar, each with its own category: `picked` by the
        owner, or the suggestion as shown. A warning goes only `alone`, by its own button."""
        if not is_user(who):
            raise FinanceError("só o dono escolhe e confirma; uma IA sugere")
        alone = alone and len(items) == 1

        def decide(ledger, row, item):
            check_open(ledger, row)
            if row.get("alerta") and not alone:
                raise FinanceError(ALERTED)
            if not item.get("picked"):
                return self._approved(row, item, who)
            self.finance.check_category(item["category"])
            return self._chosen(row, item["category"], who)

        def landed(row, item):
            return (
                row.get("estado") == CONFIRMED
                and row.get("status_banco") != REMOVED
                and bool(item.get("category"))
                and row.get("categoria") == item["category"]
            )

        with self.finance.lock:  # the rules' changes belong to the same answer
            return self._decided(self._batch(items, who, "finance_confirm", decide, landed=landed))

    def propose(self, items: list[dict[str, str]], *, who: str) -> dict[str, Any]:
        def decide(ledger, row, item):
            check_open(ledger, row)
            category = self.finance.check_category(item.get("category") or "")
            return self._judged(category, SUGGESTED, who)

        return self._batch(items, who, "finance_suggest", decide)

    def doubt(
        self, item: dict[str, str], question: str, options: list[str], *, who: str
    ) -> dict[str, Any]:
        question = plain_text(question, QUESTION_MAX)
        if not question:
            raise FinanceError("escreva a pergunta")
        options = list(dict.fromkeys(options))
        if len(options) > suggest.OPTIONS_MAX:
            raise FinanceError(f"no máximo {suggest.OPTIONS_MAX} opções")
        for category in options:
            self.finance.check_category(category)

        def decide(ledger, row, item):
            check_open(ledger, row)
            return self._judged("", DOUBT, who, question=question, options=options)

        return self._batch([item], who, "finance_doubt", decide)

    def undo(
        self, items: list[dict[str, str]], *, who: str, approval: str | None = None
    ) -> dict[str, Any]:
        """Back to the queue, with the category kept as a suggestion."""
        decider(who, approval)

        def decide(ledger, row, item):
            check_counts(ledger, row)
            if row.get("estado") != CONFIRMED:
                raise FinanceError("não está confirmado")
            return self._judged(row.get("categoria", ""), SUGGESTED, who)

        def landed(row, item):
            return (
                is_user(who)
                and bool(item.get("category"))
                and row.get("estado") == SUGGESTED
                and row.get("decidido_por") == who
                and row.get("categoria") == item["category"]
            )

        with self.finance.lock:
            return self._decided(self._batch(items, who, "finance_undo", decide, landed=landed))

    def acknowledge(self, item: dict[str, str], *, who: str) -> dict[str, Any]:
        if not is_user(who):
            raise FinanceError("só o dono confere um alerta")

        def decide(ledger, row, item):
            parts = [
                r
                for r in ledger.rows
                if r.get("parte_de") == row["id"] and r.get("status_banco") != REMOVED
            ]
            if parts:
                total = money.parse_stored(row["valor"])
                if sum(money.parse_stored(p["valor"]) for p in parts) != total:
                    raise FinanceError("as partes não somam mais o valor do banco")
            return {"alerta": ""}

        def landed(row, item):
            return row.get("status_banco") != REMOVED and not row.get("alerta")

        return self._batch([item], who, "finance_acknowledge", decide, landed=landed)

    # ---- suggestions by rule -------------------------------------------------

    def refresh_suggestions(self) -> int:
        """Only rows nobody judged, and the rule's own earlier suggestions."""
        self.finance.require()
        with self.finance.lock:
            rows = [
                view(r)
                for r in self.db.query(
                    f"SELECT t.* FROM finance_transactions t WHERE {LIVE}"
                    " ORDER BY t.date DESC, t.id"
                )
            ]
            confirmed = [r for r in rows if r["estado"] == CONFIRMED]
            open_rows = [r for r in rows if rules_may_judge(r)]
            categories = self.db.query("SELECT id, own_bank FROM finance_categories")
            wanted = suggest.suggestions(confirmed, open_rows, [dict(c) for c in categories])
            items = []
            for row in open_rows:
                now = wanted[row["id"]]
                had = suggest.Judgment(
                    row["estado"],
                    row.get("categoria") or "",
                    row.get("pergunta") or "",
                    tuple((row.get("opcoes") or "").split()),
                )
                if now != had:
                    items.append({"id": row["id"], "version": row["versao"]})

            def decide(ledger, row, item):
                check_open(ledger, row)
                if not rules_may_judge(row):
                    raise FinanceError("já foi decidido")
                new = wanted[row["id"]]
                changes = self._judged(
                    new.category, new.state, RULE, question=new.question, options=new.options
                )
                if new.state == PENDING:
                    changes.update(decidido_por="", decidido_em="")
                return changes

            if not items:
                return 0
            done = self._batch(items, RULE, "finance_suggest", decide, limit=None)
            return len(done["done"])

    # ---- helpers -------------------------------------------------------------

    def _approved(
        self, row: dict[str, str], item: dict[str, Any], who: str, words: str = ""
    ) -> dict[str, str]:
        if row.get("estado") != SUGGESTED:
            raise FinanceError("só sugestões são aprovadas assim: escolha a categoria")
        if not item.get("category") or row.get("categoria") != item["category"]:
            raise FinanceError("a categoria sugerida não é a que foi exibida")
        if row.get("alerta"):
            raise FinanceError(ALERTED)
        self.finance.check_category(item["category"])
        return self._judged(item["category"], CONFIRMED, who, approval=words)

    def _chosen(self, row: dict[str, str], category: str, who: str) -> dict[str, str]:
        changes = self._judged(category, CONFIRMED, who)
        if row.get("alerta"):
            changes["alerta"] = ""
        return changes

    def _judged(
        self,
        category: str,
        state: str,
        who: str,
        *,
        question: str = "",
        options: Iterable[str] = (),
        approval: str = "",
    ) -> dict[str, str]:
        assert state in STATES
        return {
            "categoria": category,
            "estado": state,
            "decidido_por": who,
            "decidido_em": self.finance.stamp(),
            "pergunta": question,
            "opcoes": " ".join(options),
            "aprovacao": approval,
        }

    def _decided(self, result: dict[str, Any]) -> dict[str, Any]:
        if result["done"]:
            try:
                self.refresh_suggestions()
            except (FinanceError, StorageError) as exc:  # the decision itself is saved
                log.warning("cannot refresh suggestions: %s", type(exc).__name__)
        return result

    def _batch(
        self,
        items: list[dict[str, Any]],
        who: str,
        action: str,
        decide: Decide,
        *,
        limit: int | None = BATCH_MAX,
        landed: Landed | None = None,
    ) -> dict[str, Any]:
        """{"done": the rows as they are now, "refused": [{id, reason}]}.

        With `landed`, what an earlier try already saved is done, and isn't written again."""
        self.finance.require()
        if not items:
            raise FinanceError("nenhum lançamento selecionado")
        if limit and len(items) > limit:
            raise FinanceError(f"no máximo {limit} lançamentos por vez")
        if any(not i.get("id") or not i.get("version") for i in items):
            raise FinanceError("cada lançamento precisa de id e versão")
        if len({i["id"] for i in items}) != len(items):
            raise FinanceError("lançamento repetido na lista")
        refused: dict[str, str] = {}
        done: list[str] = []
        with self.finance.lock:
            where: dict[str, set[str]] = defaultdict(set)
            ids = [i["id"] for i in items]
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                marks = ",".join("?" * len(chunk))
                for row in self.db.query(
                    f"SELECT id, path FROM finance_transactions WHERE id IN ({marks})",
                    tuple(chunk),
                ):
                    where[row["id"]].add(row["path"])
            by_path: dict[str, list[dict[str, str]]] = defaultdict(list)
            for item in items:
                paths = where.get(item["id"], set())
                if len(paths) == 1:
                    by_path[next(iter(paths))].append(item)
                else:
                    refused[item["id"]] = "lançamento não encontrado ou com id repetido"
            for path, wanted in sorted(by_path.items()):
                outcome: dict[str, str | None] = {}

                def change(ledger, wanted=wanted, outcome=outcome) -> None:
                    outcome.clear()  # runs again on a conflict
                    for item in wanted:
                        saved = ledger.get(item["id"])
                        if landed and saved and landed(saved, item):
                            outcome[item["id"]] = None
                            continue
                        try:
                            row = self.finance.fresh(ledger, item["id"], item["version"])
                            ledger.update(item["id"], decide(ledger, row, item))
                        except FinanceError as exc:
                            outcome[item["id"]] = str(exc)
                        else:
                            outcome[item["id"]] = None

                try:
                    self.finance.edit_csv(path, change, who=who, action=action)
                except (FinanceError, StorageError) as exc:
                    refused.update((i["id"], str(exc)) for i in wanted)
                    continue
                for row_id, reason in outcome.items():
                    if reason is None:
                        done.append(row_id)
                    else:
                        refused[row_id] = reason
            return {
                "done": [self.finance.transaction(i) for i in done],
                "refused": [{"id": i, "reason": reason} for i, reason in refused.items()],
            }


def rules_may_judge(row: dict[str, Any]) -> bool:
    if row.get("estado") == CONFIRMED:
        return False
    decided_by = row.get("decidido_por") or ""
    if decided_by == RULE:
        return True
    return not decided_by and (row.get("estado") or PENDING) == PENDING
