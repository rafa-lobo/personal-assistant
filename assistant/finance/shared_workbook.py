"""Render a public finance report with literal cells and static formatting."""

from __future__ import annotations

import datetime as dt
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .shared_report import Report

MONEY = '"R$" #,##0.00;-"R$" #,##0.00;"R$" 0.00'
DATE = "dd/mm/yyyy"
TIME = "dd/mm/yyyy hh:mm"
DARK = "173746"


def fill(color):
    return PatternFill("solid", fgColor=color)


def write_cell(cell, value, money=False):
    cell.value = value
    if isinstance(value, str):
        # openpyxl otherwise interprets leading '=' and error codes as special cells.
        cell.data_type = "s"
    if isinstance(value, dt.datetime):
        cell.number_format = TIME
    elif isinstance(value, dt.date):
        cell.number_format = DATE
    elif money and isinstance(value, (int, float)):
        cell.number_format = MONEY


def table(sheet, start, headers, rows, widths, *, money=(), signed=(), state=None, filter=False):
    for col, (header, width) in enumerate(zip(headers, widths, strict=True), 1):
        cell = sheet.cell(start, col, header)
        cell.fill = fill(DARK)
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        dim = sheet.column_dimensions[get_column_letter(col)]
        dim.width = max(dim.width, width)
    sheet.row_dimensions[start].height = 30
    for idx, row in enumerate(rows, start + 1):
        sheet.row_dimensions[idx].height = 29
        for col, value in enumerate(row, 1):
            cell = sheet.cell(idx, col)
            write_cell(cell, value, money=col in money)
            cell.alignment = Alignment(wrap_text=True, vertical="center")
            if (idx - start) % 2 == 0:
                cell.fill = fill("F0F5F7")
            if value and col in signed and isinstance(value, (int, float)):
                cell.font = Font(color="136044" if value > 0 else "9B302C", bold=True)
            if col == state and value != "Confirmada":
                cell.fill = fill("FFF0CB")
    end = start + len(rows)
    if filter:
        sheet.auto_filter.ref = f"A{start}:{get_column_letter(len(headers))}{end}"
        sheet.freeze_panes = f"A{start + 1}"
    return end


def workbook(report: Report, generated: dt.datetime) -> bytes:
    book = Workbook()
    book.properties.creator = ""
    book.properties.lastModifiedBy = ""
    book.properties.created = generated
    summary = book.active
    summary.title = "Resumo"
    summary.freeze_panes = "A2"
    labels = (
        ("Mês de referência", report.month),
        ("Última geração · São Paulo", generated),
        ("Última atualização bancária", report.bank_updated or "Indisponível"),
        *report.summary,
    )
    end = table(summary, 1, ("Indicador", "Resultado"), labels, (54, 25))
    for idx, (_, value) in enumerate(labels, 2):
        if isinstance(value, float):
            summary.cell(idx, 2).number_format = MONEY
    end = table(
        summary,
        end + 2,
        ("Despesas por categoria", "Valor"),
        report.categories,
        (54, 25),
        money=(2,),
    )
    table(
        summary,
        end + 2,
        ("Despesas por meio de pagamento", "Valor"),
        report.methods,
        (54, 25),
        money=(2,),
    )
    operations = book.create_sheet("Compras e movimentações")
    table(
        operations,
        1,
        (
            "Data e hora",
            "Descrição",
            "Categoria",
            "Valor total",
            "Meio de pagamento",
            "Parcelas",
            "Valor da parcela",
            "Último vencimento previsto",
            "Situação da classificação",
            "Tipo",
        ),
        report.operations,
        (20, 30, 23, 16, 19, 30, 23, 20, 19, 23),
        money=(4, 7),
        signed=(4,),
        state=9,
        filter=True,
    )
    competence = book.create_sheet("Despesas por competência")
    table(
        competence,
        1,
        (
            "Data e hora da compra",
            "Descrição",
            "Categoria",
            "Valor na competência",
            "Meio de pagamento",
            "Parcela atual",
            "Total de parcelas",
            "Vencimento",
            "Situação da classificação",
        ),
        report.competence,
        (20, 30, 23, 19, 19, 14, 14, 15, 19),
        money=(4,),
        signed=(4,),
        state=9,
        filter=True,
    )
    future = book.create_sheet("Parcelas futuras")
    end = table(
        future,
        1,
        (
            "Competência futura",
            "Vencimento previsto",
            "Descrição",
            "Categoria",
            "Parcela",
            "Valor",
            "Situação bancária",
        ),
        report.future,
        (20, 20, 30, 23, 14, 16, 19),
        money=(6,),
        signed=(6,),
        filter=True,
    )
    table(
        future,
        end + 2,
        ("Comprometimento por mês", "Previsto", "Efetivado"),
        report.commitment,
        (20, 20, 30),
        money=(2, 3),
    )
    for sheet in book:
        sheet.sheet_view.showGridLines = False
    with BytesIO() as output:
        book.save(output)
        return output.getvalue()
