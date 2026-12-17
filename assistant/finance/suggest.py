"""Suggestions without AI. Pure: it only looks at what the owner already confirmed."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable
from typing import Any, NamedTuple

from .convert import OWN_ACCOUNT
from .model import DOUBT, PENDING, SUGGESTED

OPTIONS_MAX = 3
# With only these words and no counterparty, a description doesn't say who was paid.
_GENERIC_WORDS = """a ao boleto cartao compra conta credito de debito deposito do doc efetivada
efetuada efetuado em enviada enviado no o pagamento parcela pelo pix por realizada realizado
recebida recebido saque ted transferencia via"""
_GENERIC = frozenset(_GENERIC_WORDS.split())


class Judgment(NamedTuple):
    state: str
    category: str = ""
    question: str = ""
    options: tuple[str, ...] = ()


def words(text: object) -> str:
    plain = unicodedata.normalize("NFKD", str(text or "")).casefold()
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W\d_]+", plain))


def merchant(row: dict[str, Any]) -> tuple[str, str, bool] | None:
    """(description, counterparty, is inflow), or None when it can't tell who it is."""
    description = words(row.get("descricao"))
    party = str(row.get("contraparte") or "")
    # For own accounts the bank's number is what tells them apart, so it stays.
    party = party.casefold() if party.startswith(OWN_ACCOUNT) else words(party)
    if not party and set(description.split()) <= _GENERIC:
        return None
    return description, party, row["centavos"] > 0


def suggestions(
    confirmed: Iterable[dict[str, Any]],
    open_rows: Iterable[dict[str, Any]],
    categories: Iterable[dict[str, Any]],
) -> dict[str, Judgment]:
    """What each open row deserves. `confirmed` is newest first, so ties go to the latest."""
    categories = list(categories)
    known = {c["id"] for c in categories}
    own_bank: dict[str, list[str]] = defaultdict(list)
    for category in categories:
        if category.get("own_bank"):
            own_bank[f"{OWN_ACCOUNT} (banco {category['own_bank']})"].append(category["id"])
    history: dict[tuple, Counter] = defaultdict(Counter)
    for row in confirmed:
        key = merchant(row)
        if key and row.get("categoria") in known:
            history[key][row["categoria"]] += 1

    out = {}
    for row in open_rows:
        key = merchant(row)
        found = [c for c, _ in history[key].most_common()] if key in history else []
        if row["centavos"] < 0:
            found += own_bank.get(str(row.get("contraparte") or ""), [])
        options = tuple(dict.fromkeys(found))
        if not options:
            out[row["id"]] = Judgment(PENDING)
        elif len(options) == 1:
            out[row["id"]] = Judgment(SUGGESTED, options[0])
        else:
            question = "Já usei mais de uma categoria para isto. Qual é?"
            out[row["id"]] = Judgment(DOUBT, "", question, options[:OPTIONS_MAX])
    return out
