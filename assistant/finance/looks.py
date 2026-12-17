"""How accounts, categories and payment types are drawn. Pure: names only, no markup."""

from __future__ import annotations

import re
import zlib
from collections.abc import Mapping
from typing import Any

from .model import TRANSFER_TYPES, fold

# Muted, each readable under white text. The CSS has one class per name.
COLORS = ("azul", "petroleo", "verde", "oliva", "terracota", "vinho", "roxo", "grafite")
INITIALS = re.compile(r"[^\W_]{1,2}")

CATEGORY_ICONS = {
    "house": "Casa",
    "sofa": "Móveis",
    "wrench": "Reparos",
    "zap": "Energia",
    "droplets": "Água",
    "flame": "Gás",
    "wifi": "Internet",
    "smartphone": "Celular",
    "utensils": "Comida",
    "shopping-cart": "Mercado",
    "coffee": "Café",
    "beer": "Bar",
    "car": "Carro",
    "bus": "Transporte",
    "square-parking": "Estacionamento",
    "plane": "Viagem",
    "bed": "Hospedagem",
    "heart-pulse": "Saúde",
    "pill": "Farmácia",
    "dumbbell": "Esporte",
    "sparkles": "Cuidados e limpeza",
    "graduation-cap": "Educação",
    "book-open": "Livros",
    "briefcase": "Trabalho",
    "laptop": "Eletrônicos",
    "building-2": "Empresa",
    "ticket": "Eventos",
    "tv": "Streaming",
    "palette": "Hobby",
    "shopping-bag": "Compras",
    "shirt": "Roupas",
    "users": "Família",
    "gift": "Presente",
    "heart": "Afeto e doação",
    "paw-print": "Animais",
    "repeat": "Recorrente",
    "receipt-text": "Imposto ou conta",
    "percent": "Juros e taxas",
    "landmark": "Banco",
    "hand-coins": "Dívida",
    "banknote": "Dinheiro",
    "arrow-down-to-line": "Entrada",
    "undo-2": "Reembolso",
    "arrow-left-right": "Transferência",
    "piggy-bank": "Poupança",
    "trending-up": "Investimento",
    "tag": "Outros",
}
# Word beginnings, common Portuguese words only. The first that matches wins.
KEYWORDS = (
    ("reembols estorn devoluc", "undo-2"),
    ("salari renda", "arrow-down-to-line"),
    ("freela servic trabalh profission", "briefcase"),
    ("estaciona pedagi", "square-parking"),
    ("combusti gasolin carro veicul automo", "car"),
    ("transporte onibus metro taxi", "bus"),
    ("farmac remedi medicament", "pill"),
    ("academi esporte treino", "dumbbell"),
    ("saude medic dentist exame terapia psico", "heart-pulse"),
    ("supermerc mercado feira hortifruti", "shopping-cart"),
    ("cafe padaria lanche", "coffee"),
    ("bar bares bebida", "beer"),
    ("comida comer restaurante refeic alimenta delivery", "utensils"),
    ("luz energia eletrica eletricidade", "zap"),
    ("agua saneamento", "droplets"),
    ("gas", "flame"),
    ("internet", "wifi"),
    ("celular telefon", "smartphone"),
    ("movel moveis eletrodomest decorac", "sofa"),
    ("manutenc reforma reparo obra", "wrench"),
    ("limpeza beleza cabel estetic cuidado", "sparkles"),
    ("hospedag hotel", "bed"),
    ("viagem viagens passag", "plane"),
    ("livro", "book-open"),
    ("educac curso escola faculdade estudo", "graduation-cap"),
    ("eletronic software informatic", "laptop"),
    ("streaming", "tv"),
    ("assinatura", "repeat"),
    ("hobby hobbies", "palette"),
    ("lazer evento ingresso cinema show", "ticket"),
    ("roupa vestuario calcado", "shirt"),
    ("presente", "gift"),
    ("doac dizimo", "heart"),
    ("pet pets animal animais", "paw-print"),
    ("financiament emprestim divida consorcio", "hand-coins"),
    ("juros taxa tarifa multa encargo", "percent"),
    ("imposto tributo iof ipva", "receipt-text"),
    ("investiment aporte resgate rendiment", "trending-up"),
    ("poupanca reserva", "piggy-bank"),
    ("transferenc", "arrow-left-right"),
    ("fatura banco", "landmark"),
    ("saque dinheiro", "banknote"),
    ("empresa", "building-2"),
    ("familia filho", "users"),
    ("compra compras", "shopping-bag"),
    ("casa moradia aluguel condominio habitac iptu", "house"),
)
# These only count as whole words: as beginnings they would match too much.
_WHOLE_WORDS = "bar gas luz pet agua casa show obra"
_WHOLE = frozenset(_WHOLE_WORDS.split())
NATURE_ICONS = {
    "receita": "arrow-down-to-line",
    "divida": "hand-coins",
    "movimentacao": "arrow-left-right",
}

# Four marks in all, so credit stands out: it is drawn as a filled card with the bank's
# initial, and is the only mark in the bank's color. The others are sprite icons.
CARD, BARCODE, PERCENT, ARROWS = "cartao", "barcode", "percent", "arrow-left-right"
PAYMENTS = {  # key: mark, how it is called in words
    "credito": (CARD, "cartão de crédito"),
    "boleto": (BARCODE, "boleto ou convênio"),
    "tarifa": (PERCENT, "tarifa, juros ou encargo"),
    "pix": (ARROWS, "Pix"),
    "debito": (ARROWS, "cartão de débito"),
    "transferencia": (ARROWS, "transferência"),
    "credito_liberado": (ARROWS, "crédito liberado"),
    "aplicacao": (ARROWS, "aplicação"),
    "dinheiro": (ARROWS, "dinheiro"),
    "conta": (ARROWS, "conta"),
}
_PAYMENT_TYPES = {
    **dict.fromkeys(TRANSFER_TYPES, "transferencia"),
    "PORTABILIDADE_SALARIO": "transferencia",
    "FOLHA_PAGAMENTO": "transferencia",
    "PIX": "pix",
    "BOLETO": "boleto",
    "CONVENIO_ARRECADACAO": "boleto",
    "CARTAO": "debito",
    "OPERACAO_CREDITO": "credito_liberado",
    "RESGATE_APLIC_FINANCEIRA": "aplicacao",
    "RENDIMENTO_APLIC_FINANCEIRA": "aplicacao",
    "SAQUE": "dinheiro",
    "DEPOSITO": "dinheiro",
}
_GENERIC_NAMES = "banco banking bank conta corrente cartao credito poupanca investimento de do da"
_NOT_A_BANKS_NAME = frozenset(_GENERIC_NAMES.split())


def payment(account_kind: str | None, bank_type: str | None) -> tuple[str, str]:
    """(mark, label), from the account and the type the bank gave. Never a guess from text."""
    code = bank_type or ""
    if account_kind == "cartao":
        key = "credito"
    elif account_kind == "dinheiro":
        key = "dinheiro"
    elif code.startswith(("TARIFA_", "ENCARGOS_")):
        key = "tarifa"
    else:
        key = _PAYMENT_TYPES.get(code, "conta")
    return PAYMENTS[key]


def category_icon(category: Mapping[str, Any]) -> str:
    """The owner's choice, else a guess from the name, the group and the nature."""
    if category.get("icon") in CATEGORY_ICONS:
        return category["icon"]
    for text in (category.get("label"), category.get("grp")):
        found = re.findall(r"[a-z0-9]+", fold(text))
        for starts, name in KEYWORDS:
            for start in starts.split():
                if any(w == start or (start not in _WHOLE and w.startswith(start)) for w in found):
                    return name
    return NATURE_ICONS.get(category.get("nature") or "", "tag")


def bank_mark(account: Mapping[str, Any]) -> tuple[str, str]:
    """(initials, color name). An account and a card of the same bank get the same mark."""
    name = account.get("institution") or account.get("name") or ""
    found = re.findall(r"[^\W_]+", fold(name))
    key = next((w for w in found if w not in _NOT_A_BANKS_NAME), found[0] if found else "?")
    color = account.get("color")
    if color not in COLORS:
        color = COLORS[zlib.crc32(key.encode()) % len(COLORS)]
    return account.get("initials") or key[0].upper(), color
