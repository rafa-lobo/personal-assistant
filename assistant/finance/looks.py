"""How accounts, categories and payment types are drawn. Pure: names only, no markup."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .model import TRANSFER_TYPES, fold

# The pictures in static/banks, by Pluggy's connector id: the whole set, never one bank.
_PICTURES = """201 202 203 204 205 206 208 211 212 214 215 219 223 228 238 247 651 652 653 654 656
    657 659 661 663 671 674 676 705 708 711 716 720"""
LOGO_PICTURES = tuple(_PICTURES.split())
_SAME_PICTURE = {  # connectors whose picture is another's
    **{str(n): str(n - 400) for n in (601, 602, 603, 604, 606, 608, 611, 612, 615, 619, 647)},
    "717": "716",
    "719": "716",
}
LOGO_IDS = tuple(sorted((*LOGO_PICTURES, *_SAME_PICTURE)))
# These have a second file for dark backgrounds.
_WITH_DARK = """201 202 203 204 211 212 214 215 219 223 228 238 651 653 654 657 659 661 663 674 676
    705 708 711 716 720"""
DARK_PICTURES = frozenset(_WITH_DARK.split())
NO_LOGO = "nenhum"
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
    "scissors": "Barbearia",
    "bike": "Bicicleta",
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
    ("bicicleta bike", "bike"),
    ("barbear barbeiro cabelei", "scissors"),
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

# Four marks in all, sprite icons of one size. Credit is the only filled one, so it stands out.
CARD, BARCODE, PERCENT, ARROWS = "card-filled", "barcode", "percent", "arrow-left-right"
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


def initials(account: Mapping[str, Any]) -> str:
    """Drawn without a logo. An account and a card of the same bank get the same one."""
    name = account.get("institution") or account.get("name") or ""
    found = re.findall(r"[^\W_]+", fold(name))
    key = next((w for w in found if w not in _NOT_A_BANKS_NAME), found[0] if found else "?")
    return account.get("initials") or key[0].upper()


def known_logo(value: object) -> str | None:
    """A logo id or NO_LOGO, from what a note or a bank sent. None for anything else."""
    if type(value) not in (int, str):
        return None
    text = str(value)
    return text if text == NO_LOGO or text in LOGO_IDS else None


def chosen_logo(account: Mapping[str, Any]) -> str:
    """What the owner chose: a picture, NO_LOGO, or "" for the automatic one."""
    chosen = known_logo(account.get("logo")) or ""
    return _SAME_PICTURE.get(chosen, chosen)


def account_logo(account: Mapping[str, Any]) -> str | None:
    """The chosen logo, else the bank connector's. None is the initial."""
    logo = chosen_logo(account) or known_logo(account.get("connector"))
    if not logo or logo == NO_LOGO:
        return None
    return _SAME_PICTURE.get(logo, logo)


def picture(logo: str | None) -> dict[str, str] | None:
    """The files of a logo, for light and for dark backgrounds."""
    if not logo or logo not in LOGO_IDS:
        return None
    name = _SAME_PICTURE.get(logo, logo)
    dark = f"{name}-dark.svg" if name in DARK_PICTURES else ""
    return {"id": name, "light": f"{name}.svg", "dark": dark}
