"""The review queue: rules and AIs suggest, and only the owner's decision confirms.

Every action names the rows and the version of each one as it was shown. A row that
changed meanwhile is refused, and the others in the same batch still go through.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any

from ..storage.base import StorageError
from . import links, money, purchases, suggest
from .derived import IS_SPLIT, LIVE, Derived
from .ledger import Ledger
from .linking import FinanceLinks, restored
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
from .service import (
    LINKED,
    RULE,
    FinanceService,
    check_counts,
    decider,
    is_user,
    view,
)

log = logging.getLogger(__name__)

BATCH_MAX = 200
QUESTION_MAX = 200
LATEST_READ = 200  # enough rows for a few purchases, installments included

Decide = Callable[[Ledger, dict[str, str], dict[str, str], links.Book], dict[str, str]]


def check_open(ledger: Ledger, row: dict[str, str], book: links.Book) -> None:
    check_counts(ledger, row)
    if row.get("vinculo") or row["id"] in book.settled:
        raise FinanceError(LINKED)
    if row.get("estado") == CONFIRMED:
        raise FinanceError("já está confirmado")


class FinanceReview:
    def __init__(self, finance: FinanceService):
        self.finance = finance
        self.db = finance.db
        self.links = FinanceLinks(finance, self._refresh_after)

    # ---- reading -------------------------------------------------------------

    def counts(self) -> dict[str, int]:
        self.finance.require()
        out = {"recentes": 0, "historico": 0}
        for row in self._open(self.finance._derived()):
            out["historico" if row["batch"] == HISTORY else "recentes"] += 1
        return out

    def queue(self, *, history: bool = False, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        """A page of `open_rows`."""
        items = self.open_rows(history=history)
        limit, offset = max(1, min(limit, BATCH_MAX)), max(0, offset)
        return {"total": len(items), "offset": offset, "items": items[offset : offset + limit]}

    def open_rows(self, *, history: bool = False) -> list[dict[str, Any]]:
        """Open rows: suggestions, then doubts, then the rest, with a merchant's rows together."""
        derived = self.finance._derived()
        return _in_order(self.finance.views(self._open(derived, history), derived))

    def to_review(self, *, history: bool = False) -> int:
        """How many decisions wait: a purchase in installments is one."""
        # On every finance page, and a count needs no card dates.
        derived = self.finance._derived()
        return self._waiting(derived, self.links.board(derived), history)[1]

    def _open(self, derived: Derived, history: bool | None = None) -> list[Any]:
        self.finance.require()
        rows = self.db.query(
            f"SELECT t.* FROM finance_transactions t WHERE {LIVE} AND t.state != ?"
            " ORDER BY t.date DESC, t.id",
            (CONFIRMED,),
        )
        settled = derived.links.settled  # decided on the row that points at it
        return [
            r
            for r in rows
            if r["id"] not in settled and (history is None or (r["batch"] == HISTORY) == history)
        ]

    def _waiting(
        self, derived: Derived, board: list[dict[str, Any]], history: bool
    ) -> tuple[list[Any], int]:
        """(open rows that no suggested link decides, how many decisions wait)."""
        taken = set()
        for card in board:
            taken.add(card["row"]["id"])
            taken |= {o["target"] for o in card["options"] if o["kind"] == links.TRANSFER}
        rest = [r for r in self._open(derived, history) if r["id"] not in taken]
        count = len(purchases.purchases([view(r) for r in rest]))
        return rest, count + sum(1 for card in board if card["history"] == history)

    def screen(self, *, history: bool = False) -> dict[str, Any]:
        """What Revisar shows of one queue, read once."""
        self.finance.require()
        derived = self.finance._derived()
        board = self.links.board(derived)
        recentes, old = (self._waiting(derived, board, queue) for queue in (False, True))
        rows = (old if history else recentes)[0]
        return {
            "rows": _in_order(self.finance.views(rows, derived)),
            "waiting": {"recentes": recentes[1], "historico": old[1]},
            "links": self.links.suggested(history=history, derived=derived, board=board),
            "broken": self.links.flagged(derived),
            "flags": self.flags(derived),
            "recent": self.recent(derived=derived),
        }

    def preview(self, limit: int = 3) -> dict[str, Any]:
        """For Hoje: the month's totals and the newest purchases waiting for a decision,
        or the latest ones when none waits."""
        today = self.finance.today()
        derived = self.finance._derived()
        board = self.links.board(derived)
        rest, waiting = self._waiting(derived, board, False)
        if waiting:
            pointing = [card["row"] for card in board if not card["history"]]
            shown = purchases.purchases(self.finance.views([*rest, *pointing], derived))
            found = sorted(shown, key=lambda p: p[0]["data"], reverse=True)
        else:
            rows = self.db.query(
                f"SELECT t.* FROM finance_transactions t WHERE {LIVE} AND t.date <= ?"
                " ORDER BY t.date DESC, t.id LIMIT ?",
                (today.isoformat(), LATEST_READ),
            )
            found = purchases.purchases(self.finance.views(rows, derived))
        totals = self.finance.totals(f"{today:%Y-%m}")
        return {
            "totals": totals,
            "waiting": waiting,
            "flags": len(self.flags(derived)) + len(self.links.flagged(derived)),
            "purchases": found[:limit],
        }

    def flags(self, derived: Derived | None = None) -> list[dict[str, Any]]:
        """Warnings on rows that aren't in the queue: confirmed, or replaced by their parts."""
        self.finance.require()
        derived = derived or self.finance._derived()
        rows = self.db.query(
            f"SELECT t.*, {IS_SPLIT} AS is_split FROM finance_transactions t"
            " WHERE COALESCE(json_extract(t.data, '$.alerta'), '') != ''"
            " AND COALESCE(t.bank_status, '') != ?"
            " ORDER BY t.date DESC, t.id",
            (REMOVED,),
        )
        book = derived.links
        shown = [r for r in rows if r["is_split"] or book.state(r) == CONFIRMED]
        return self.finance.views(shown, derived)

    def recent(self, limit: int = 20, derived: Derived | None = None) -> list[dict[str, Any]]:
        self.finance.require()
        derived = derived or self.finance._derived()
        settled = derived.links.settled  # undone on the row that points at it
        rows = self.db.query(
            f"SELECT t.* FROM finance_transactions t WHERE {LIVE} AND t.state = ?"
            " AND COALESCE(json_extract(t.data, '$.decidido_em'), '') != ''"
            " ORDER BY json_extract(t.data, '$.decidido_em') DESC, t.id LIMIT ?",
            (CONFIRMED, limit + len(settled)),
        )
        return self.finance.views([r for r in rows if r["id"] not in settled][:limit], derived)

    # ---- deciding ------------------------------------------------------------

    def approve(
        self, items: list[dict[str, str]], *, who: str, approval: str | None = None
    ) -> dict[str, Any]:
        """Confirm suggestions exactly as they were shown: same category and version."""
        words = decider(who, approval)

        def decide(ledger, row, item, book):
            check_open(ledger, row, book)
            if row.get("estado") != SUGGESTED:
                raise FinanceError("só sugestões são aprovadas assim: escolha a categoria")
            if not item.get("category") or row.get("categoria") != item["category"]:
                raise FinanceError("a categoria sugerida não é a que foi exibida")
            if row.get("alerta"):
                raise FinanceError("tem um alerta: confira este lançamento sozinho, no app")
            self.finance.check_category(item["category"])
            return self._judged(item["category"], CONFIRMED, who, approval=words)

        return self._decided(self._batch(items, who, "finance_confirm", decide))

    def choose(self, items: list[dict[str, str]], category: str, *, who: str) -> dict[str, Any]:
        """The owner picks the category. A doubt or a warning is decided one at a time."""
        if not is_user(who):
            raise FinanceError("só o dono escolhe e confirma; uma IA sugere")
        self.finance.check_category(category)
        alone = len(items) == 1

        def decide(ledger, row, item, book):
            check_open(ledger, row, book)
            if not alone and (row.get("estado") == DOUBT or row.get("alerta")):
                raise FinanceError("dúvidas e alertas são decididos um por um")
            changes = self._judged(category, CONFIRMED, who)
            if row.get("alerta"):
                changes["alerta"] = ""
            return changes

        return self._decided(self._batch(items, who, "finance_confirm", decide))

    def propose(self, items: list[dict[str, str]], *, who: str) -> dict[str, Any]:
        def decide(ledger, row, item, book):
            check_open(ledger, row, book)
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

        def decide(ledger, row, item, book):
            check_open(ledger, row, book)
            return self._judged("", DOUBT, who, question=question, options=options)

        return self._batch([item], who, "finance_doubt", decide)

    def undo(
        self, items: list[dict[str, str]], *, who: str, approval: str | None = None
    ) -> dict[str, Any]:
        """Back to the queue, with the category kept as a suggestion. A link is one decision
        with its category, so it is undone whole."""
        words = decider(who, approval)

        def decide(ledger, row, item, book):
            check_counts(ledger, row)
            if row.get("vinculo"):
                return restored(row, who, words, self.finance.stamp())
            if row["id"] in book.settled:
                raise FinanceError("confirmado por um vínculo: desfaça o vínculo")
            if row.get("estado") != CONFIRMED:
                raise FinanceError("não está confirmado")
            return self._judged(row.get("categoria", ""), SUGGESTED, who)

        return self._decided(self._batch(items, who, "finance_undo", decide))

    def acknowledge(self, item: dict[str, str], *, who: str) -> dict[str, Any]:
        if not is_user(who):
            raise FinanceError("só o dono confere um alerta")

        def decide(ledger, row, item, book):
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

        return self._batch([item], who, "finance_acknowledge", decide)

    # ---- suggestions by rule -------------------------------------------------

    def refresh_suggestions(self) -> int:
        """Only rows nobody judged, and the rule's own earlier suggestions."""
        self.finance.require()
        with self.finance.lock:
            book = self.finance._derived().links
            rows = [
                view(r)
                for r in self.db.query(
                    f"SELECT t.* FROM finance_transactions t WHERE {LIVE}"
                    " ORDER BY t.date DESC, t.id"
                )
                if r["id"] not in book.settled
            ]
            # A refund's category is its purchase's: it says nothing of who sent the money.
            confirmed = [
                r
                for r in rows
                if r["estado"] == CONFIRMED
                and (links.parse(r.get("vinculo")) or ("",))[0] not in links.OFFSETS
            ]
            open_rows = [r for r in rows if _rules_may_judge(r) and not r.get("vinculo")]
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

            def decide(ledger, row, item, book):
                check_open(ledger, row, book)
                if not _rules_may_judge(row):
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
            self._refresh_after()
        return result

    def _refresh_after(self) -> None:
        try:
            self.refresh_suggestions()
        except (FinanceError, StorageError) as exc:  # the decision itself is saved
            log.warning("cannot refresh suggestions: %s", type(exc).__name__)

    def _batch(
        self,
        items: list[dict[str, str]],
        who: str,
        action: str,
        decide: Decide,
        *,
        limit: int | None = BATCH_MAX,
    ) -> dict[str, Any]:
        """{"done": the rows as they are now, "refused": [{id, reason}]}."""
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
            book = self.finance._derived().links  # read under the lock, as the writes are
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
                        try:
                            row = self.finance.fresh(ledger, item["id"], item["version"])
                            ledger.update(item["id"], decide(ledger, row, item, book))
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
            derived = self.finance._derived()
            rows_done = [self.finance._row(i) for i in done]
            return {
                "done": self.finance.views(rows_done, derived),
                "refused": [{"id": i, "reason": reason} for i, reason in refused.items()],
            }


def _in_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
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


def _rules_may_judge(row: dict[str, Any]) -> bool:
    if row.get("estado") == CONFIRMED:
        return False
    decided_by = row.get("decidido_por") or ""
    if decided_by == RULE:
        return True
    return not decided_by and (row.get("estado") or PENDING) == PENDING
