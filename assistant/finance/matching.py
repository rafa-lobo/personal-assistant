"""Match what the bank lists now with the rows already in the ledger. Pure."""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .convert import Incoming
from .model import REMOVED

NEAR_DAYS = 4


@dataclass
class Plan:
    matched: list[tuple[dict[str, str], Incoming]] = field(default_factory=list)
    # new rows, and whether each may duplicate one that is already there
    added: list[tuple[Incoming, bool]] = field(default_factory=list)
    absent: list[dict[str, str]] = field(default_factory=list)


def normalized(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", plain))


def _near(row: dict[str, str], new: Incoming) -> bool:
    if row.get("valor") != new.cells["valor"]:
        return False
    if row.get("parcela", "") != new.cells["parcela"]:
        return False
    try:
        day = dt.date.fromisoformat(row.get("data", ""))
    except ValueError:
        return False
    return abs((day - new.day).days) <= NEAR_DAYS


def match(rows: list[dict[str, str]], incoming: list[Incoming]) -> Plan:
    """`rows` are all of one account. Order: id, the bank's id, then a fingerprint among
    the rows that vanished. Anything ambiguous is a new row with a flag, never a merge."""
    bank = [r for r in rows if r.get("origem") == "pluggy"]
    by_id: dict[str, dict[str, str]] = {}
    for row in bank:
        for old in row.get("ids_anteriores", "").split():
            by_id.setdefault(old, row)
    for row in bank:
        if row.get("id_externo"):
            by_id[row["id_externo"]] = row

    plan = Plan()
    claimed: set[str] = set()

    def claim(row: dict[str, str], new: Incoming) -> None:
        claimed.add(row["id"])
        plan.matched.append((row, new))

    left = []
    # A row's current id wins over one of its previous ids.
    for new in sorted(
        incoming,
        key=lambda n: (by_id.get(n.external_id) or {}).get("id_externo") != n.external_id,
    ):
        row = by_id.get(new.external_id)
        if row and row["id"] not in claimed:
            claim(row, new)
        else:
            left.append(new)

    by_provider = defaultdict(list)
    for row in bank:
        if row.get("id_banco") and row["id"] not in claimed:
            by_provider[row["id_banco"]].append(row)
    provider_uses = Counter(n.cells["id_banco"] for n in left)
    still = []
    for new in left:
        provider = new.cells["id_banco"]
        options = by_provider.get(provider, []) if provider else []
        if len(options) == 1 and provider_uses[provider] == 1 and _near_day(options[0], new):
            claim(options[0], new)
        else:
            still.append(new)

    vanished = [r for r in bank if r["id"] not in claimed and r.get("status_banco") != REMOVED]
    options_of, wanted = [], Counter()
    for new in still:
        text = normalized(new.cells["descricao"])
        options = [
            r for r in vanished if _near(r, new) and normalized(r.get("descricao", "")) == text
        ]
        options_of.append(options)
        wanted.update(r["id"] for r in options)
    others = [
        r
        for r in rows
        if r.get("origem", "manual") in ("", "manual") and r.get("status_banco") != REMOVED
    ]
    for new, options in zip(still, options_of, strict=True):
        if len(options) == 1 and wanted[options[0]["id"]] == 1:
            claim(options[0], new)
        else:
            plan.added.append((new, any(_near(r, new) for r in vanished + others)))

    plan.absent = [r for r in bank if r["id"] not in claimed and r.get("status_banco") != REMOVED]
    return plan


def _near_day(row: dict[str, str], new: Incoming) -> bool:
    """A bank id repeated by every installment or every month must not merge them."""
    if row.get("parcela", "") != new.cells["parcela"]:
        return False
    try:
        day = dt.date.fromisoformat(row.get("data", ""))
    except ValueError:
        return False
    return abs((day - new.day).days) <= NEAR_DAYS
