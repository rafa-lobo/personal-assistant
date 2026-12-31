"""Monthly CSV ledgers, edited record by record.

A record nobody changed keeps its exact text: order, quoting, unknown columns
and malformed lines survive every write. Only changed records are rendered.
"""

from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass, field

COLUMNS = (
    # identity
    "id",
    "conta",
    "origem",
    "id_externo",
    "id_banco",
    "ids_anteriores",
    "lote",
    # dates
    "data",
    "competencia",
    "fechamento",
    "data_caixa",
    "data_banco",
    "hora",  # of `data`, when the bank says it
    # money
    "valor",
    "moeda",
    "valor_original",
    "saldo_apos",
    # bank
    "descricao",
    "descricao_banco",
    "contraparte",
    "tipo_banco",
    "parcela",
    "parcelas",
    "compra_grupo",  # optional owner-supplied identity shared across installments
    "fatura",
    "status_banco",
    "alerta",
    # judgment
    "categoria",
    "estado",
    "decidido_por",
    "decidido_em",
    "pergunta",
    "opcoes",
    "aprovacao",
    "nota",
    "descricao_editada",
    "descricao_editada_por",
    # relations
    "espaco",
    "espaco_editado",
    "espaco_editado_por",
    "espaco_aprovacao",
    "vinculo",
    "vinculo_base",
    "vinculo_antes",
    "vinculo_sugerido",
    "vinculo_sugerido_por",
    "vinculo_recusados",
    "vinculo_desfeito_por",
    "vinculo_desfeito_em",
    "vinculo_aprovacao",
    "recorrencia",
    "parte_de",
    "desfeita_por",
    "desfeita_em",
    "desfeita_aprovacao",
)


class LedgerError(ValueError):
    pass


def render(cells: list[str]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerow(cells)
    return out.getvalue()


def row_version(row: dict[str, str]) -> str:
    """Changes whenever a non-empty cell changes, so a stale approval can be refused."""
    cells = "\x1f".join(f"{k}={v}" for k, v in sorted(row.items()) if v)
    return hashlib.sha256(cells.encode()).hexdigest()[:12]


@dataclass
class Record:
    raw: str
    row: dict[str, str] | None  # None: malformed, kept as it is
    line: int


@dataclass
class Ledger:
    header: list[str]
    header_raw: str
    records: list[Record] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @classmethod
    def empty(cls) -> Ledger:
        return cls(list(COLUMNS), render(list(COLUMNS)))

    @classmethod
    def parse(cls, text: str) -> Ledger:
        """Raises LedgerError when the file can't be split into records safely."""
        if not text.strip():
            return cls.empty()
        lines = io.StringIO(text, newline="").readlines()
        reader = csv.reader(lines, strict=True)
        parsed: list[tuple[list[str], str, int]] = []
        start = 0
        try:
            for cells in reader:
                parsed.append((cells, "".join(lines[start : reader.line_num]), start + 1))
                start = reader.line_num
        except csv.Error:
            raise LedgerError(f"CSV inválido perto da linha {start + 1}") from None
        header, header_raw, _ = parsed[0]
        if "id" not in header or len(set(header)) != len(header):
            raise LedgerError("cabeçalho sem 'id' ou com colunas repetidas")
        ledger = cls(header, header_raw)
        seen: set[str] = set()
        for cells, raw, line in parsed[1:]:
            row = None
            if not any(cells):
                pass  # blank line: kept, not a problem
            elif len(cells) != len(header):
                ledger.problems.append(
                    f"linha {line}: {len(cells)} colunas, esperadas {len(header)}"
                )
            else:
                candidate = dict(zip(header, cells, strict=True))
                if not candidate["id"]:
                    ledger.problems.append(f"linha {line}: sem id")
                elif candidate["id"] in seen:
                    ledger.problems.append(f"linha {line}: id repetido")
                else:
                    seen.add(candidate["id"])
                    row = candidate
            ledger.records.append(Record(raw, row, line))
        return ledger

    @property
    def rows(self) -> list[dict[str, str]]:
        return [dict(r.row) for r in self.records if r.row is not None]

    def get(self, row_id: str) -> dict[str, str] | None:
        record = self._record(row_id)
        return dict(record.row) if record and record.row is not None else None

    def add(self, row: dict[str, str]) -> None:
        if not row.get("id") or self._record(row["id"]):
            raise LedgerError("linha nova precisa de um id que ainda não existe")
        self._add_columns([k for k, v in row.items() if v and k not in self.header])
        if self.records:
            last = self.records[-1]
            if last.raw and not last.raw.endswith("\n"):
                last.raw += "\n"
        elif not self.header_raw.endswith("\n"):
            self.header_raw += "\n"
        full = {k: str(row.get(k, "")) for k in self.header}
        self.records.append(Record(render(list(full.values())), full, 0))

    def update(self, row_id: str, changes: dict[str, str]) -> bool:
        record = self._record(row_id)
        if record is None or record.row is None:
            raise LedgerError("lançamento não encontrado")
        if changes.get("id", row_id) != row_id:
            raise LedgerError("o id de um lançamento nunca muda")
        changed = {k: str(v) for k, v in changes.items() if record.row.get(k, "") != str(v)}
        if not changed:
            return False
        self._add_columns([k for k in changed if k not in self.header])
        record.row.update(changed)
        new = render([record.row.get(k, "") for k in self.header])
        record.raw = new if record.raw.endswith("\n") else new[:-1]
        return True

    def text(self) -> str:
        return self.header_raw + "".join(r.raw for r in self.records)

    def _record(self, row_id: str) -> Record | None:
        return next((r for r in self.records if r.row and r.row["id"] == row_id), None)

    def _add_columns(self, names: list[str]) -> None:
        if not names:
            return
        self.header += names
        self.header_raw = _append_cells(self.header_raw, render(names)[:-1])
        for record in self.records:
            if record.row is not None:
                record.raw = _append_cells(record.raw, ",".join("" for _ in names))
                record.row.update(dict.fromkeys(names, ""))


def _append_cells(raw: str, cells: str) -> str:
    body = raw.removesuffix("\n")
    return f"{body},{cells}{raw[len(body) :]}"
