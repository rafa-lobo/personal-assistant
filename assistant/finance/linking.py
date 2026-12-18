"""Linking: a link and its category are one decision, refused as one if either side changed.

Rules and AIs only suggest. A link is undone to exactly what was there before it.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from typing import Any

from ..storage.base import NotFound
from . import links, money, pairing
from .derived import END, LIVE, Derived
from .ledger import Ledger, LedgerError
from .links import CELLS, JUDGMENT, KINDS, OFFSETS, PAYMENT, TRANSFER
from .model import CONFIRMED, HISTORY, PENDING, STATES, FinanceError, fold, parse_date
from .service import FinanceService, check_counts, decider, is_user, searchable, view

CANDIDATES_MAX = 100
REFUSED_MAX = 50
MOVEMENT = "movimentacao"
CHANGED = "um dos lados mudou desde que foi exibido; nada foi ligado. Confira de novo"


def restored(row: dict[str, str], who: str, words: str, stamp: str) -> dict[str, str]:
    """The cells that undo a row's link: the judgment it had, and who undid it."""
    blank = {**dict.fromkeys(JUDGMENT, ""), "estado": PENDING}
    try:
        before = json.loads(row.get("vinculo_antes") or "")
        was = {**blank, **{key: str(before.get(key) or blank[key]) for key in JUDGMENT}}
        if was["estado"] not in STATES or (was["estado"] == CONFIRMED and not was["categoria"]):
            was = blank
    except (ValueError, AttributeError):  # edited by hand: ask again, never guess
        was = blank
    return {
        **was,
        "vinculo": "",
        "vinculo_base": "",
        "vinculo_antes": "",
        "vinculo_desfeito_por": who,
        "vinculo_desfeito_em": stamp,
        "vinculo_aprovacao": words,
    }


def _cells(row) -> dict[str, str]:
    return json.loads(row["data"])


class FinanceLinks:
    def __init__(self, finance: FinanceService, decided: Callable[[], None]):
        self.finance = finance
        self.db = finance.db
        self._decided = decided

    # ---- what may be linked --------------------------------------------------

    def _problem(self, kind: str, row, other, derived: Derived) -> str:
        """Why this link can't be made now, or nothing. Categories are not judged here."""
        book = derived.links
        if problem := links.gone(row):
            return f"{problem}: não dá para ligar"
        if kind != PAYMENT and (problem := links.gone(other)):
            return f"{problem}: não dá para ligar"
        if problem := links.wrong(kind, row, other, derived.accounts, derived.space):
            return problem
        target = other["id"]
        if row["link"] and row["link"] != f"{kind}:{target}":
            return "este lançamento já está ligado: desfaça o vínculo antes"
        if book.inbound.get(row["id"]):
            return "este lançamento já é o outro lado de um vínculo"
        if kind == PAYMENT:
            return ""
        if other["link"]:
            return "o outro lançamento já tem um vínculo"
        claims = [f for f in book.inbound.get(target, ()) if f.row["id"] != row["id"]]
        if kind == TRANSFER and claims:
            return "o outro lançamento já está ligado a uma transferência"
        if kind in OFFSETS:
            before = book.refunded(other, but=row["id"])
            return links.too_much(row["cents"], before, other)
        return ""

    def _end(self, transaction_id: str):
        rows = self.db.query(f"{END} WHERE t.id = ?", (transaction_id,))
        if len(rows) != 1:
            raise FinanceError(f"lançamento não encontrado: {transaction_id}")
        return rows[0]

    def _ends(
        self, kind: str, row_id: str, version: str, target: str, seen: str, derived: Derived
    ) -> tuple[Any, Any]:
        """Both sides from the index, refused unless both are what was shown."""
        if kind not in KINDS:
            raise FinanceError("tipo de vínculo inválido: use " + ", ".join(KINDS))
        if not version or not seen:
            raise FinanceError("mande a versão dos dois lados, como foram exibidos")
        row = self._end(row_id)
        if kind == PAYMENT:
            other = derived.all_bills.get(target)
            if other is None:
                raise FinanceError(f"fatura não encontrada: {target}")
            current = links.bill_print(other)
        else:
            other = self._end(target)
            current = other["version"]
        if row["version"] != version or current != seen:
            raise FinanceError(CHANGED)
        return row, other

    def _still(self, kind: str, row, other, seen: str, ledger: Ledger) -> dict[str, str]:
        """The other side as its file says now. The same read when it is the same file."""
        path = other["path"]
        if path != row["path"]:
            try:
                ledger = Ledger.parse(self.finance.vault.read_text(path)[0])
            except (NotFound, LedgerError, UnicodeDecodeError):
                raise FinanceError(CHANGED) from None
        current = ledger.get(other["id"])
        if current is None:
            raise FinanceError(CHANGED)
        if kind == PAYMENT:
            try:
                bill = {
                    "id": other["id"],
                    "account": current.get("conta", ""),
                    "due": parse_date(current.get("vencimento")).isoformat(),
                    "cents": money.parse_stored(current.get("valor", "")),
                }
            except (FinanceError, money.MoneyError):
                raise FinanceError(CHANGED) from None
            if links.bill_print(bill) != seen:
                raise FinanceError(CHANGED)
            return {}
        try:
            current = self.finance.fresh(ledger, other["id"], seen)
        except FinanceError:
            raise FinanceError(CHANGED) from None
        check_counts(ledger, current)
        return current

    # ---- deciding ------------------------------------------------------------

    def link(
        self,
        kind: str,
        transaction_id: str,
        version: str,
        target: str,
        target_version: str,
        category: str | None,
        *,
        who: str,
        approval: str | None = None,
    ) -> dict[str, Any]:
        """Confirm a link with the category shown: one write, on the row that points.

        Doing it again on the same link says that it still holds after a change."""
        self.finance.require()
        words = decider(who, approval)
        with self.finance.lock:
            derived = self.finance._derived()
            row, other = self._ends(kind, transaction_id, version, target, target_version, derived)
            if problem := self._problem(kind, row, other, derived):
                raise FinanceError(problem)
            if kind in OFFSETS:
                if other["state"] != CONFIRMED or not other["category"]:
                    raise FinanceError("confirme a categoria da compra primeiro")
                if category != other["category"]:
                    raise FinanceError("a categoria da compra não é a que foi exibida")
            else:
                if not category:
                    raise FinanceError("escolha a categoria do vínculo")
                self.finance.check_category(category)
                if self.finance.natures().get(category) != MOVEMENT:
                    raise FinanceError("este vínculo usa uma categoria de movimentação")

            def change(ledger: Ledger) -> None:
                current = self.finance.fresh(ledger, transaction_id, version)
                check_counts(ledger, current)
                aimed = self._still(kind, row, other, target_version, ledger)
                if not is_user(who) and (current.get("alerta") or aimed.get("alerta")):
                    raise FinanceError("tem um alerta: confira este vínculo sozinho, no app")
                # Saying that it still holds keeps what was there before the first time.
                before = current.get("vinculo_antes") if current.get("vinculo") else ""
                if not before:
                    before = json.dumps(
                        {key: current[key] for key in JUDGMENT if current.get(key)},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                refused = (current.get("vinculo_recusados") or "").split()
                changes = {
                    "categoria": category,
                    "estado": CONFIRMED,
                    "decidido_por": who,
                    "decidido_em": self.finance.stamp(),
                    "pergunta": "",
                    "opcoes": "",
                    "aprovacao": words,
                    **dict.fromkeys(CELLS, ""),
                    "vinculo": f"{kind}:{target}",
                    "vinculo_base": links.base(kind, row, other),
                    "vinculo_antes": before,
                    "vinculo_recusados": " ".join(r for r in refused if r != target),
                }
                if current.get("alerta"):
                    changes["alerta"] = ""
                ledger.update(transaction_id, changes)

            self.finance.edit_csv(row["path"], change, who=who, action="finance_link")
            self._decided()
            return self.finance.transaction(transaction_id)

    def propose(
        self,
        kind: str,
        transaction_id: str,
        version: str,
        target: str,
        target_version: str,
        *,
        who: str,
    ) -> dict[str, Any]:
        """An AI's suggestion. It changes no category, state or total."""
        self.finance.require()
        with self.finance.lock:
            derived = self.finance._derived()
            row, other = self._ends(kind, transaction_id, version, target, target_version, derived)
            if row["link"]:
                raise FinanceError("este lançamento já está ligado")
            if problem := self._problem(kind, row, other, derived):
                raise FinanceError(problem)

            def change(ledger: Ledger) -> None:
                current = self.finance.fresh(ledger, transaction_id, version)
                check_counts(ledger, current)
                self._still(kind, row, other, target_version, ledger)
                if target in (current.get("vinculo_recusados") or "").split():
                    raise FinanceError("o dono já recusou este vínculo")
                suggested = {"vinculo_sugerido": f"{kind}:{target}", "vinculo_sugerido_por": who}
                ledger.update(transaction_id, suggested)

            self.finance.edit_csv(row["path"], change, who=who, action="finance_link_suggest")
            return self.finance.transaction(transaction_id)

    def unlink(
        self,
        transaction_id: str,
        version: str,
        target: str,
        *,
        who: str,
        approval: str | None = None,
    ) -> dict[str, Any]:
        """Undo a row's link, or turn down a suggested one."""
        self.finance.require()
        words = decider(who, approval)
        if not version:
            raise FinanceError("mande a versão do lançamento, como foi exibido")
        with self.finance.lock:
            row = self._end(transaction_id)
            if not row["link"]:
                return self.refuse(transaction_id, version, [target], who=who, approval=approval)
            if target != links.target_of(row["link"]):
                raise FinanceError("o vínculo deste lançamento é com outro")

            def change(ledger: Ledger) -> None:
                current = self.finance.fresh(ledger, transaction_id, version)
                changes = restored(current, who, words, self.finance.stamp())
                ledger.update(transaction_id, changes)

            self.finance.edit_csv(row["path"], change, who=who, action="finance_unlink")
            self._decided()
            return self.finance.transaction(transaction_id)

    def refuse(
        self,
        transaction_id: str,
        version: str,
        targets: list[str],
        *,
        who: str,
        approval: str | None = None,
    ) -> dict[str, Any]:
        """None of these: they are not suggested again for this row."""
        self.finance.require()
        words = decider(who, approval)
        if not version or not targets:
            raise FinanceError("mande a versão e o que foi recusado")
        with self.finance.lock:
            row = self._end(transaction_id)
            if row["version"] != version:
                raise FinanceError("o lançamento mudou desde que foi exibido; confira de novo")
            offered = {links.target_of(row["link_suggested"])} if row["link_suggested"] else set()
            for card in self.board():
                if card["row"]["id"] == transaction_id:
                    offered |= {option["target"] for option in card["options"]}
            if not set(targets) <= offered:
                raise FinanceError("não há vínculo nem sugestão com este lançamento")

            def change(ledger: Ledger) -> None:
                current = self.finance.fresh(ledger, transaction_id, version)
                refused = [*(current.get("vinculo_recusados") or "").split(), *targets]
                changes = {
                    "vinculo_recusados": " ".join(list(dict.fromkeys(refused))[-REFUSED_MAX:]),
                    "vinculo_desfeito_por": who,
                    "vinculo_desfeito_em": self.finance.stamp(),
                    "vinculo_aprovacao": words,
                }
                if links.target_of(current.get("vinculo_sugerido", "")) in targets:
                    changes |= {"vinculo_sugerido": "", "vinculo_sugerido_por": ""}
                ledger.update(transaction_id, changes)

            self.finance.edit_csv(row["path"], change, who=who, action="finance_link_refuse")
            return self.finance.transaction(transaction_id)

    # ---- suggestions -------------------------------------------------------

    def board(self, derived: Derived | None = None) -> list[dict[str, Any]]:
        """One card per row that could point, newest first, with what it could point at."""
        derived = derived or self.finance._derived()
        book = derived.links
        bills = []
        for bill in derived.all_bills.values():
            left = bill["cents"] + sum(f.row["cents"] for f in book.payments(bill["id"]))
            bills.append({**bill, "left": left})
        owed = json.dumps([-b["left"] for b in bills if b["left"] > 0])
        # Only what could pair: open rows, the opposite amount near them, the amounts left on
        # bills and what an AI proposed.
        found = self.db.query(
            f"{END} WHERE {LIVE} AND (t.state != ?"
            " OR t.id IN (SELECT b.id FROM finance_transactions o"
            "  JOIN finance_transactions b ON b.cents = -o.cents"
            "  AND b.date >= date(o.date, ?) AND b.date <= date(o.date, ?)"
            "  WHERE o.state != ?)"
            " OR t.cents IN (SELECT value FROM json_each(?))"
            " OR t.link_suggested IS NOT NULL"
            " OR t.id IN (SELECT substr(link_suggested, instr(link_suggested, ':') + 1)"
            "  FROM finance_transactions WHERE link_suggested IS NOT NULL))"
            " ORDER BY t.date DESC, t.id",
            (CONFIRMED, *pairing.AROUND, CONFIRMED, owed),
        )
        rows = {r["id"]: r for r in found}
        natures = self.finance.natures()
        movements = {c for c, nature in natures.items() if nature == MOVEMENT}
        cards = {a for a in derived.accounts if links.is_card(derived.accounts, a)}

        able, refused, options = [], {}, defaultdict(dict)
        for row in found:
            cells = view(row)
            refused[row["id"]] = set((cells.get("vinculo_recusados") or "").split())
            if pairing.usable(cells) and row["id"] not in book.settled:
                able.append({**cells, "espaco": derived.space(row)})
            if proposed := links.parse(row["link_suggested"]):
                by = cells.get("vinculo_sugerido_por") or "regra"
                options[row["id"]][proposed] = by
        for pair in (
            *pairing.transfers(able, cards, movements),
            *pairing.payments(able, bills, cards, movements),
            *pairing.refunds(able, movements),
        ):
            options[pair.row].setdefault((pair.kind, pair.target), "regra")

        usual = self._usual(book, movements)
        out = []
        for row in found:
            row_options = []
            for (kind, target), by in options.get(row["id"], {}).items():
                other = derived.all_bills.get(target) if kind == PAYMENT else rows.get(target)
                if other is None or row["link"] or target in refused[row["id"]]:
                    continue
                if self._problem(kind, row, other, derived):
                    continue
                category = _category(kind, row, other, movements, usual)
                row_options.append(_option(kind, row, other, category) | {"by": by})
            if row_options:
                out.append({"row": row, "options": row_options})
        wanted = Counter(o["target"] for card in out for o in card["options"])
        pointing = {card["row"]["id"] for card in out}
        for card in out:
            options_here = card["options"]
            card["ask"] = (
                len(options_here) > 1
                or wanted[card["row"]["id"]] > 0
                or any(wanted[o["target"]] > 1 or o["target"] in pointing for o in options_here)
            )
            card["category"] = options_here[0]["category"] if len(options_here) == 1 else ""
            # A transfer decides both rows: it waits in Histórico only when both are there.
            sides = [o["other"] for o in options_here if o["kind"] == TRANSFER]
            card["history"] = all(r["batch"] == HISTORY for r in (card["row"], *sides))
        return out

    def suggested(
        self,
        *,
        history: bool = False,
        derived: Derived | None = None,
        board: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """The cards of one queue, as they are shown."""
        self.finance.require()
        derived = derived or self.finance._derived()
        board = self.board(derived) if board is None else board
        cards = [card for card in board if card["history"] == history]
        return [
            {
                **card,
                "row": self._view(card["row"], derived),
                "options": [self._option_shown(o, derived) for o in card["options"]],
            }
            for card in cards
        ]

    def _usual(self, book: links.Book, movements: set[str]) -> dict[str, str]:
        """Per kind, the category his links already use, else the only one there is."""
        used: dict[str, Counter] = defaultdict(Counter)
        for found in book.links.values():
            if not found.broken and found.row["category"] in movements:
                used[found.kind][found.row["category"]] += 1
        only = next(iter(movements)) if len(movements) == 1 else ""
        return {
            kind: used[kind].most_common(1)[0][0] if used[kind] else only
            for kind in (TRANSFER, PAYMENT)
        }

    # ---- showing -------------------------------------------------------------

    def _view(self, row, derived: Derived) -> dict[str, Any]:
        return self.finance.views([row], derived)[0]

    def _option_shown(self, option: dict[str, Any], derived: Derived) -> dict[str, Any]:
        out = {**option, "other": None, "bill": None}
        if option["other"] is not None:
            if option["kind"] == PAYMENT:
                out["bill"] = {**option["other"], "version": option["target_version"]}
            else:
                out["other"] = self._view(option["other"], derived)
        return out

    def _entry(self, found: links.Link, derived: Derived) -> dict[str, Any]:
        option = _option(found.kind, found.row, found.other, found.row["category"] or "")
        option["target"] = found.target
        keep = found.changed
        if found.kind in OFFSETS and found.other is not None:
            option["category"] = found.other["category"] or ""
            keep = keep and found.other["state"] == CONFIRMED and bool(option["category"])
        return {
            **self._option_shown(option, derived),
            "row": self._view(found.row, derived),
            "problem": found.problem,
            "broken": bool(found.broken),
            "keep": keep,
        }

    def flagged(self, derived: Derived | None = None) -> list[dict[str, Any]]:
        """Links to look at: a side was removed, split or changed."""
        self.finance.require()
        derived = derived or self.finance._derived()
        found = [f for f in derived.links.links.values() if f.problem]
        found.sort(key=lambda f: f.row["date"], reverse=True)
        return [self._entry(f, derived) for f in found]

    def of(self, transaction_id: str, derived: Derived | None = None) -> list[dict[str, Any]]:
        """A row's links in both directions."""
        self.finance.require()
        derived = derived or self.finance._derived()
        book, out = derived.links, []
        if found := book.links.get(transaction_id):
            entry = self._entry(found, derived) | {"pointing": True, "also": []}
            if found.kind == PAYMENT:
                paying = book.payments(found.target)
                entry["also"] = [
                    self._view(f.row, derived) for f in paying if f.row["id"] != transaction_id
                ]
            out.append(entry)
        for found in book.inbound.get(transaction_id, ()):
            if found.kind != PAYMENT:
                out.append(
                    self._entry(found, derived)
                    | {"pointing": False, "also": [], "other": self._view(found.row, derived)}
                )
        return out

    def candidates(self, transaction_id: str, text: str = "") -> list[dict[str, Any]]:
        """What he may link this row to by hand, per kind and the nearest dates first."""
        self.finance.require()
        derived = self.finance._derived()
        this = self._end(transaction_id)
        if this["link"] or not this["live"]:
            return []
        natures = self.finance.natures()
        movements = {c for c, nature in natures.items() if nature == MOVEMENT}
        usual = self._usual(derived.links, movements)
        wanted = " ".join(fold(text).split())
        others = [
            r
            for r in self.db.query(
                f"{END} WHERE {LIVE} AND (t.cents > 0) != ?", (int(this["cents"] > 0),)
            )
            if not wanted or wanted in searchable(_cells(r))
        ]
        tried: list[tuple[str, Any, Any]] = []
        if this["cents"] > 0:
            tried += [(TRANSFER, r, this) for r in others if r["cents"] == -this["cents"]]
            refund = links.REFUND
            tried += [
                (refund, this, r) for r in others if r["state"] == CONFIRMED and r["category"]
            ]
        else:
            tried += [(TRANSFER, this, r) for r in others if r["cents"] == -this["cents"]]
            tried += [(PAYMENT, this, b) for b in derived.all_bills.values()]
            if this["state"] == CONFIRMED and this["category"]:
                tried += [(links.REFUND, r, this) for r in others]
        near = parse_date(this["date"])

        def distance(item: tuple[str, Any, Any]) -> tuple[int, str]:
            kind, row, other = item
            end = other if row["id"] == this["id"] else row
            day = end["due"] if kind == PAYMENT else end["date"]
            try:
                return abs((parse_date(day) - near).days), end["id"]
            except FinanceError:
                return 10**6, end["id"]

        # The exact-amount kinds first, whatever the dates.
        sections: dict[str, list[dict[str, Any]]] = {kind: [] for kind, _, _ in tried}
        for kind, row, other in sorted(tried, key=distance):
            shown = sections[kind]
            if len(shown) >= CANDIDATES_MAX or self._problem(kind, row, other, derived):
                continue
            category = _category(kind, row, other, movements, usual)
            option = self._option_shown(_option(kind, row, other, category), derived)
            shown.append(option | {"row": self._view(row, derived)})
        return [
            {
                "kind": kind,
                "options": options,
                "offsets": kind in OFFSETS,
                "category": _same(o["category"] for o in options),
            }
            for kind, options in sections.items()
            if options
        ]


def _same(values: Iterable[str]) -> str:
    found = set(values)
    return next(iter(found)) if len(found) == 1 else ""


def _category(kind: str, row, other, movements: set[str], usual: dict[str, str]) -> str:
    if kind in OFFSETS:
        return (other["category"] or "") if other["state"] == CONFIRMED else ""
    if row["category"] in movements:
        return row["category"]
    if kind == TRANSFER and other["category"] in movements:
        return other["category"]
    return usual[kind]


def _option(kind: str, row, other, category: str) -> dict[str, Any]:
    """Both versions and the category: what one approval is about."""
    seen = ""
    if other is not None:
        seen = links.bill_print(other) if kind == PAYMENT else other["version"]
    return {
        "kind": kind,
        "label": KINDS.get(kind, "Vínculo"),
        "source": row["id"],
        "version": row["version"],
        "target": other["id"] if other is not None else "",
        "target_version": seen,
        "category": category,
        "other": other,
    }
