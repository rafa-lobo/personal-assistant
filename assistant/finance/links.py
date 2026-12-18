"""Links between transactions: what each kind allows and what a confirmed one changes. Pure.

A link is written only on the row that points: payment to bill, refund to purchase, money out
to money in. Everything about the other side is derived when it is read.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from . import suggest
from .convert import BILL_PAYMENT, short_hash
from .model import CONFIRMED, REMOVED, space_of
from .purchases import TOLERANCE

TRANSFER, PAYMENT = "transferencia", "pagamento_fatura"
REFUND, REPAID = "estorno", "reembolso"
KINDS = {
    TRANSFER: "Transferência",
    PAYMENT: "Pagamento de fatura",
    REFUND: "Estorno",
    REPAID: "Reembolso",
}
OFFSETS = (REFUND, REPAID)  # they take the category of what they give back
JUDGMENT = ("categoria", "estado", "decidido_por", "decidido_em", "pergunta", "opcoes", "aprovacao")
CELLS = (
    "vinculo",
    "vinculo_base",
    "vinculo_antes",
    "vinculo_sugerido",
    "vinculo_sugerido_por",
    "vinculo_recusados",
    "vinculo_desfeito_por",
    "vinculo_desfeito_em",
    "vinculo_aprovacao",
)

Space = Callable[[Any], str]


def parse(raw: str | None) -> tuple[str, str] | None:
    kind, colon, target = (raw or "").partition(":")
    if colon and kind in KINDS and target and not any(c.isspace() for c in target):
        return kind, target
    return None


def target_of(raw: str) -> str:
    """What a cell points at. An unreadable one is itself, so that it can still be undone."""
    found = parse(raw)
    return found[1] if found else raw


def row_print(row) -> str:
    """The facts a link was decided on. Not the version: a note doesn't put it in question."""
    return short_hash(row["account"], row["date"], str(row["cents"]))[:12]


def bill_print(bill) -> str:
    """A bill's version."""
    return short_hash(bill["id"], bill["account"], bill["due"], str(bill["cents"]))[:12]


def base(kind: str, row, other) -> str:
    target = bill_print(other) if kind == PAYMENT else row_print(other)
    return f"{row_print(row)}:{target}"


def is_card(accounts: Mapping[str, Any], account: str) -> bool:
    return accounts.get(account, {}).get("kind") == "cartao"


def wrong(kind: str, row, other, accounts: Mapping[str, Any], space: Space) -> str:
    """Why these two can't be such a link, or nothing."""
    cents, here = row["cents"], row["account"]
    if kind == TRANSFER:
        if cents >= 0 or other["cents"] <= 0:
            return "uma transferência liga uma saída a uma entrada"
        if here == other["account"]:
            return "uma transferência é entre duas contas"
        if is_card(accounts, here) or is_card(accounts, other["account"]):
            return "cartão não faz transferência: use pagamento de fatura"
        if -cents != other["cents"]:
            return "os valores da transferência não são iguais"
        if space(row) != space(other):
            return "as contas são de espaço diferente: isto não é uma transferência"
    elif kind == PAYMENT:
        if cents >= 0 or is_card(accounts, here):
            return "uma fatura é paga por uma saída de uma conta"
        if other["cents"] <= 0:
            return "esta fatura não tem valor a pagar"
        card = accounts.get(other["account"])
        if card is None:
            return "o cartão desta fatura não existe mais"
        if space(row) != space_of(row["date"], card["space"], card["spaces"]):
            return "a conta e o cartão são de espaço diferente"
    elif kind in OFFSETS:
        if cents <= 0 or other["cents"] >= 0:
            return "um estorno ou reembolso liga uma entrada a uma saída"
        if json.loads(row["data"]).get("tipo_banco") == BILL_PAYMENT:
            return "um pagamento de fatura não é estorno"
        if space(row) != space(other):
            return "são de espaços diferentes: mude o espaço de um dos lançamentos antes"
    else:
        return "tipo de vínculo inválido: use " + ", ".join(KINDS)
    return ""


def too_much(amount: int, before: int, purchase) -> str:
    """Refunds go up to the purchase. One of an installment may give back every installment."""
    cells = json.loads(purchase["data"])
    count = cells.get("parcelas") or ""
    installments = count.isdecimal() and int(count) > 1
    cap = abs(purchase["cents"]) * (int(count) if installments else 1)
    cap += TOLERANCE if installments else 0
    foreign = (cells.get("moeda") or "BRL") != "BRL"
    # In another currency the refund's exchange rate is another: refused only once covered.
    over = before >= cap if foreign else before + amount > cap
    return "o total devolvido passa do valor da compra" if over else ""


def purchase_of(row) -> tuple[tuple | None, str]:
    """(what the installments of one purchase share, which installment this is)"""
    cells = json.loads(row["data"])
    count = cells.get("parcelas") or ""
    if not (count.isdecimal() and int(count) > 1):
        return None, ""
    said = suggest.words(cells.get("descricao"))
    key = (row["account"], row["date"], count, said, cells.get("contraparte") or "")
    return key, cells.get("parcela") or ""


def gone(row) -> str:
    if row["live"]:
        return ""
    if row["bank_status"] != REMOVED and row["is_split"]:
        return "um lançamento ligado foi dividido"
    return "um lançamento ligado foi removido"


@dataclass
class Link:
    row: Any
    kind: str
    target: str
    other: Any = None  # a transaction, or a bill
    broken: str = ""  # changes nothing derived
    changed: bool = False  # still valid, to be looked at

    @property
    def problem(self) -> str:
        if self.broken:
            return self.broken
        return "um lado mudou depois de ligado: confira" if self.changed else ""


class Book:
    """Every link of the index, judged together: what one claims decides what another may."""

    def __init__(
        self,
        linked: list[Any],
        targets: dict[str, Any],
        bills: Mapping[str, Any],
        accounts: Mapping[str, Any],
        space: Space,
    ):
        self.links: dict[str, Link] = {}
        self.inbound: dict[str, list[Link]] = defaultdict(list)
        self.settled: dict[str, Link] = {}
        self._bought: dict[str, tuple[tuple | None, str]] = {}
        for row in linked:
            kind, target = parse(row["link"]) or ("", row["link"])
            found = Link(row, kind, target)
            found.other = (bills if kind == PAYMENT else targets).get(target)
            found.broken, found.changed = _state(found, accounts, space)
            self.links[row["id"]] = found
            if kind:
                self.inbound[target].append(found)
        self._claims()
        for found in self.links.values():
            if found.kind == TRANSFER and not found.broken:
                self.settled[found.target] = found

    def _claims(self) -> None:
        found = self.links.values()
        claimed = Counter(f.target for f in found if f.kind == TRANSFER and f.row["live"])
        for link in found:
            if link.broken:
                continue
            if link.kind == TRANSFER and claimed[link.target] > 1:
                link.broken = "duas transferências dizem ser o mesmo lançamento"
            elif link.kind != PAYMENT and link.other["link"]:
                link.broken = "o lançamento ligado já tem outro vínculo"
            elif link.kind in OFFSETS:
                self._bought[link.target] = purchase_of(link.other)
        refunds = [f for f in found if f.kind in OFFSETS and not f.broken]
        # All judged on the same reading: one over the limit doesn't make room for another.
        judged = [
            (f, too_much(f.row["cents"], self.refunded(f.other, but=f.row["id"]), f.other))
            for f in refunds
        ]
        for link, problem in judged:
            link.broken = problem

    def refunded(self, bought, *, but: str = "") -> int:
        """What was given back of a purchase, through this row or another installment of it.
        The same installment twice is another purchase that looks the same."""
        key, number = purchase_of(bought)
        targets = {bought["id"]}
        if key:
            for target, (other_key, other_number) in self._bought.items():
                if other_key == key and other_number != number:
                    targets.add(target)
        return sum(
            f.row["cents"]
            for target in targets
            for f in self.inbound.get(target, ())
            if f.kind in OFFSETS and not f.broken and f.row["id"] != but
        )

    def payments(self, bill: str) -> list[Link]:
        return [f for f in self.inbound.get(bill, ()) if f.kind == PAYMENT and not f.broken]

    def category(self, row) -> str | None:
        if into := self.settled.get(row["id"]):
            return into.row["category"]
        out = self.links.get(row["id"])
        if not out or out.broken or out.kind not in OFFSETS:
            return row["category"]
        # Only what he confirmed for the purchase moves what he confirmed for the refund.
        bought = out.other
        follows = bought["state"] == CONFIRMED and bought["category"]
        return bought["category"] if follows else row["category"]

    def state(self, row) -> str:
        return CONFIRMED if row["id"] in self.settled else row["state"]

    def shown(self, row) -> dict[str, Any]:
        """The cells that a link changes when a row is read."""
        out: dict[str, Any] = {}
        if into := self.settled.get(row["id"]):
            decided = json.loads(into.row["data"])
            out = {key: decided.get(key, "") for key in JUDGMENT}
            out |= {"pergunta": "", "opcoes": ""}
        if row["id"] in self.settled or row["id"] in self.links:
            out |= {"categoria": self.category(row) or "", "estado": self.state(row)}
        if row["id"] in self.links and (problem := self.links[row["id"]].problem):
            out["vinculo_problema"] = problem
        if inbound := self.inbound.get(row["id"]):
            out["vinculado_por"] = sorted(f.row["id"] for f in inbound)
        return out


def _state(found: Link, accounts: Mapping[str, Any], space: Space) -> tuple[str, bool]:
    if not found.kind:
        return "o vínculo está ilegível: desfaça", False
    if problem := gone(found.row):
        return problem, False
    written = json.loads(found.row["data"]).get("vinculo_base")
    if found.row["state"] != CONFIRMED or not written:
        return "o vínculo não foi confirmado no app: desfaça", False
    if found.other is None:
        what = "a fatura ligada" if found.kind == PAYMENT else "o lançamento ligado"
        return f"{what} não existe mais", False
    if found.kind != PAYMENT and (problem := gone(found.other)):
        return problem, False
    changed = written != base(found.kind, found.row, found.other)
    if problem := wrong(found.kind, found.row, found.other, accounts, space):
        return (f"algo mudou e {problem}" if changed else problem), False
    return "", changed
