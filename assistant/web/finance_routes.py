"""Finance pages. Everything goes through FinanceService and nothing is cacheable."""

from __future__ import annotations

import datetime as dt
import functools
import logging
import re
import uuid
from typing import Any
from urllib.parse import quote, urlencode

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from ..finance import links, looks, money, suggest
from ..finance.model import (
    ACCOUNT_KINDS,
    ACCOUNT_SIDES,
    CONFIRMED,
    DEFAULT_SPACE,
    DOUBT,
    NATURES,
    REMOVED,
    STATES,
    SUGGESTED,
    FinanceError,
    add_months,
    parse_date,
    parse_month,
)
from ..finance.purchases import purchases
from ..finance.review import BATCH_MAX
from ..finance.service import USER
from ..storage.base import StorageError
from ..tasks.service import TaskError
from .finance_view import (
    accounts_shown,
    amount,
    categories_shown,
    day_label,
    full_day,
    local_list,
    purchase_shown,
    statement,
)
from .formatting import MONTHS, MONTHS_LONG
from .routes import NO_STORE, api_user, page_user, render, templates

PAGE_SIZE = 500  # a whole month, so each day's total is whole
QUEUE_SIZE = 100
LINK_SAYS = {  # seen from the row that points, and from the other one
    True: {
        links.TRANSFER: "Transferência para",
        links.PAYMENT: "Pagamento de",
        links.REFUND: "Estorno de",
        links.REPAID: "Reembolso de",
    },
    False: {
        links.TRANSFER: "Transferência vinda de",
        links.REFUND: "Estornado por",
        links.REPAID: "Reembolsado por",
    },
}
CANDIDATE_TITLES = {
    links.TRANSFER: "Transferência entre contas",
    links.PAYMENT: "Pagamento de fatura",
    links.REFUND: "Estorno ou reembolso",
}
ALERTS = {
    "possivel_duplicata": "possível duplicata",
    "valor_alterado": "o banco mudou o valor",
    "valor_alterado_dividido": "o banco mudou o valor do que foi dividido",
}
log = logging.getLogger(__name__)
PAGES = {  # the finance section a template belongs to
    "financas_revisar.html": "revisar",
    "financas_contas.html": "contas",
    "financas_categorias.html": "categorias",
    "financas_conexoes.html": "conexoes",
}


def no_store(response: Response) -> None:
    response.headers.update(NO_STORE)


router = APIRouter(prefix="/financas", dependencies=[Depends(no_store)])


def month_label(month: str) -> str:
    return f"{MONTHS[int(month[5:7]) - 1].capitalize()} {month[:4]}"


def space_label(space: str) -> str:
    return space.replace("-", " ").capitalize()


templates.env.filters["brl"] = money.brl
templates.env.filters["espaco"] = space_label
templates.env.filters["valor"] = amount
templates.env.globals.update(
    month_label=month_label,
    finance_states=STATES,
    payment=looks.payment,
    day_label=day_label,
    full_day=full_day,
    alerts=ALERTS,
)


def _svc(request: Request):
    return request.app.state.services.finance


def page(request: Request, name: str, status_code: int = 200, **ctx: Any) -> HTMLResponse:
    svc = _svc(request)
    if svc.enabled:
        ctx.setdefault("fin", PAGES.get(name, "extrato"))
        if "review_count" not in ctx:
            ctx["review_count"] = request.app.state.services.finance_review.to_review()
    response = render(request, name, status_code=status_code, nav="financas", **ctx)
    response.headers.update(NO_STORE)
    return response


def failed(request: Request, exc: Exception, status_code: int = 400) -> HTMLResponse:
    return page(request, "erro.html", status_code, message=str(exc))


def back(path: str, message: str) -> RedirectResponse:
    joiner = "&" if "?" in path else "?"
    url = f"{path}{joiner}msg={quote(message)}"
    return RedirectResponse(url, status_code=303, headers=NO_STORE)


async def write(fn, **kwargs):
    """Run a service write off the event loop, as the owner."""
    return await anyio.to_thread.run_sync(functools.partial(fn, who=USER, **kwargs))


def signed(value: str, direction: str) -> str:
    """The forms ask for a positive amount plus Saída or Entrada."""
    value = value.strip()
    if value.startswith("-"):
        raise FinanceError("digite o valor sem sinal e escolha saída ou entrada")
    return f"-{value}" if direction == "saida" else value


def day_number(value: str) -> int | None:
    value = value.strip()
    if not value:
        return None
    if not re.fullmatch(r"[0-9]{1,2}", value):
        raise FinanceError("o dia deve ser um número de 1 a 31")
    return int(value)


def month_url(svc, row: dict[str, Any]) -> str:
    """The statement where a row is: its month, in its space."""
    url = f"/financas?mes={row['competencia']}"
    if row["espaco"] != svc.spaces()[0]:
        url += f"&{urlencode({'espaco': row['espaco']})}"
    return url


def choices(svc) -> dict[str, Any]:
    categories = svc.categories()
    groups: dict[str, list] = {}
    for category in categories:
        groups.setdefault(category["grp"], []).append(category)
    accounts = svc.accounts(include_inactive=True)
    return {
        "accounts": accounts,
        "account_names": {a["id"]: a["name"] for a in accounts},
        "category_groups": groups,
        "category_names": {c["id"]: f"{c['grp']} · {c['label']}" for c in categories},
        "account_marks": accounts_shown(accounts),
        "category_marks": categories_shown(categories),
    }


@router.get("", response_class=HTMLResponse)
def overview(
    request: Request,
    mes: str = "",
    conta: str = "",
    tipo: str = "",
    categoria: str = "",
    estado: str = "",
    q: str = "",
    espaco: str = "",
    inicio: int = 0,
):
    page_user(request)
    svc = _svc(request)
    if not svc.enabled:
        return page(request, "financas_desligado.html")
    try:
        month = parse_month(mes) if mes else f"{svc.today():%Y-%m}"
        rows = svc.transactions(
            month=month,
            account=conta or None,
            account_kind=tipo or None,
            category=categoria or None,
            state=estado or None,
            text=q.strip() or None,
            space=espaco or None,
            limit=PAGE_SIZE,
            offset=inicio,
        )
        totals = svc.totals(month, conta or None, tipo or None, space=rows["space"])
    except FinanceError as exc:
        return failed(request, exc)
    shown = choices(svc)
    query = [(k, v) for k, v in request.query_params.multi_items() if v and k != "msg"]
    return page(
        request,
        "financas.html",
        groups=statement(rows, month, shown["category_marks"]),
        here=f"/financas?{urlencode(query)}" if query else "/financas",
        today=svc.today(),
        month=month,
        prev_month=add_months(month, -1),
        next_month=add_months(month, 1),
        rows=rows,
        totals=totals,
        page_size=PAGE_SIZE,
        filters={
            "espaco": espaco,
            "tipo": tipo,
            "conta": conta,
            "categoria": categoria,
            "estado": estado,
            "q": q,
        },
        sides={"": "Tudo", **ACCOUNT_SIDES},
        msg=request.query_params.get("msg"),
        **shown,
    )


@router.get("/resumo", response_class=HTMLResponse)
def preview(request: Request):
    """Hoje's finance preview, fetched after that page opens so it is never in the offline copy."""
    try:
        api_user(request)
    except HTTPException as exc:
        # Not a redirect: the login page would be put inside Hoje.
        return Response(status_code=exc.status_code, headers=NO_STORE)
    svc = _svc(request)
    if not svc.enabled:
        return Response(status_code=404, headers=NO_STORE)
    found = request.app.state.services.finance_review.preview()
    month = found["totals"]["month"]
    ctx = {
        "month": month,
        "month_name": MONTHS_LONG[int(month[5:7]) - 1],
        "totals": found["totals"],
        "waiting": found["waiting"],
        "flags": found["flags"],
        "shown": [purchase_shown(p) for p in found["purchases"]],
        **choices(svc),
    }
    return templates.TemplateResponse(request, "_financas_resumo.html", ctx, headers=NO_STORE)


def _new_page(request: Request, form: dict, error: str | None = None, status_code: int = 200):
    return page(
        request,
        "financas_novo.html",
        status_code,
        form=form,
        error=error,
        **choices(_svc(request)),
    )


@router.get("/nova", response_class=HTMLResponse)
def new_page(request: Request):
    page_user(request)
    svc = _svc(request)
    try:
        svc.require()
    except FinanceError as exc:
        return failed(request, exc)
    return _new_page(request, {"data": svc.today().isoformat(), "chave": uuid.uuid4().hex})


@router.post("/nova", response_class=HTMLResponse)
async def new_submit(request: Request):
    page_user(request)
    form = {k: str(v) for k, v in (await request.form()).items()}
    try:
        row = await write(
            _svc(request).create_transaction,
            account=form.get("conta", ""),
            date=form.get("data", ""),
            amount=signed(form.get("valor", ""), form.get("sentido", "saida")),
            description=form.get("descricao", ""),
            category=form.get("categoria") or None,
            note=form.get("nota"),
            key=form.get("chave") or None,
        )
    except (FinanceError, StorageError) as exc:
        return _new_page(request, form, str(exc), 422)
    return back(month_url(_svc(request), row), "Lançamento criado")


def _detail_page(
    request: Request,
    row_id: str,
    error: str | None = None,
    status_code: int = 200,
    volta: str | None = None,
    linking: bool = False,
    searched: str = "",
):
    svc = _svc(request)
    linker = request.app.state.services.finance_review.links
    try:
        svc.require()
        row = svc.transaction(row_id)
        parent = None
        if row.get("parte_de") and row.get("versao_origem") and row.get("status_banco") != REMOVED:
            parent = svc.transaction(row["parte_de"])
    except FinanceError as exc:
        return failed(request, exc, 404)
    parts, spaces = svc.parts(row_id), svc.spaces()
    row_links = linker.of(row_id)
    # The category is the link's on the row that points, and on a transfer's other side.
    linked = any(
        e["pointing"]
        or (e["kind"] == links.TRANSFER and row["estado"] == CONFIRMED and not e["broken"])
        for e in row_links
    )
    transfer = any(e["kind"] == links.TRANSFER for e in row_links)
    can_link = not (linked or transfer or parts) and row.get("status_banco") != REMOVED
    return page(
        request,
        "financas_item.html",
        status_code,
        row=row,
        volta=local_list(volta) or month_url(svc, row),
        amount=money.to_stored(abs(row["centavos"])).replace(".", ","),
        split=bool(parts),
        parts=parts,
        parent=parent,
        today=svc.today(),
        row_links=row_links,
        linked=linked,
        can_link=can_link,
        linking=linking,
        searched=searched,
        link_candidates=linker.candidates(row_id, searched) if can_link and linking else [],
        link_says=LINK_SAYS,
        candidate_titles=CANDIDATE_TITLES,
        spaces=spaces,
        space_options=list(dict.fromkeys([*spaces, DEFAULT_SPACE])),
        error=error,
        msg=request.query_params.get("msg"),
        **choices(svc),
    )


@router.get("/l/{row_id}", response_class=HTMLResponse)
def detail(request: Request, row_id: str, volta: str = "", ligar: str = "", busca: str = ""):
    page_user(request)
    return _detail_page(request, row_id, volta=volta, linking=bool(ligar), searched=busca.strip())


@router.post("/l/{row_id}", response_class=HTMLResponse)
async def detail_submit(request: Request, row_id: str):
    page_user(request)
    submitted = await request.form()
    form = {k: str(v) for k, v in submitted.items()}
    svc = _svc(request)
    version, action = form.get("versao"), form.get("acao")
    volta = local_list(form.get("volta"))
    try:
        if action == "categoria":
            message = "Categoria confirmada" if form.get("categoria") else "Categoria removida"
            await write(
                svc.update_transaction,
                transaction_id=row_id,
                version=version,
                category=form.get("categoria", ""),
            )
        elif action == "nota":
            message = "Nota salva"
            await write(
                svc.update_transaction,
                transaction_id=row_id,
                version=version,
                note=form.get("nota", ""),
            )
        elif action in ("descricao", "original"):
            typed = form.get("exibida", "").strip() if action == "descricao" else ""
            message = "Descrição salva" if typed else "Descrição do banco de volta"
            current = svc.transaction(row_id)
            if typed and typed == current["titulo"] and not current.get("descricao_editada"):
                message = "Descrição sem mudança"  # saving the default title is not an edit
            else:
                await write(
                    svc.update_transaction,
                    transaction_id=row_id,
                    version=version,
                    display_description=typed,
                )
        elif action == "dados":
            message = "Dados salvos"
            await write(
                svc.update_transaction,
                transaction_id=row_id,
                version=version,
                date=form.get("data", ""),
                amount=signed(form.get("valor", ""), form.get("sentido", "saida")),
                description=form.get("descricao", ""),
            )
        elif action == "dividir":
            total = svc.transaction(row_id)["centavos"]
            direction = "saida" if total < 0 else "entrada"
            parts = [
                {
                    "amount": signed(form[f"parte{i}"], direction),
                    "category": form.get(f"categoria{i}") or None,
                }
                for i in range(1, 5)
                if form.get(f"parte{i}", "").strip()
            ]
            await write(svc.split_transaction, transaction_id=row_id, parts=parts, version=version)
            return back(volta or "/financas", "Lançamento dividido")
        elif action == "espaco":
            message = "Espaço salvo"
            await write(
                svc.set_space,
                transaction_id=row_id,
                space=form.get("espaco", ""),
                version=version,
            )
        elif action in ("ligar", "desligar"):
            linker = request.app.state.services.finance_review.links
            verb = "desfazer" if action == "desligar" else action
            message = await anyio.to_thread.run_sync(_link_action, linker, verb, submitted)
        elif action == "juntar":
            message = "Divisão desfeita"
            items = [{"id": row_id, "version": version or ""}]
            for value in submitted.getlist("item"):
                part, _, seen = str(value).partition("|")
                items.append({"id": part, "version": seen})
            await write(svc.undo_split, transaction_id=row_id, items=items)
        elif action == "remover":
            await write(svc.update_transaction, transaction_id=row_id, version=version, remove=True)
            return back(volta or "/financas", "Lançamento removido dos totais")
        else:
            raise FinanceError("ação desconhecida")
    except (FinanceError, StorageError) as exc:
        return _detail_page(request, row_id, str(exc), 422, volta, linking=action == "ligar")
    path = f"/financas/l/{row_id}"
    return back(f"{path}?volta={quote(volta, safe='')}" if volta else path, message)


def _accounts_page(request: Request, error: str | None = None, status_code: int = 200):
    svc = _svc(request)
    try:
        svc.require()
    except FinanceError as exc:
        return failed(request, exc)
    return page(
        request,
        "financas_contas.html",
        status_code,
        kinds=ACCOUNT_KINDS,
        colors=looks.COLORS,
        today=svc.today().isoformat(),
        error=error,
        msg=request.query_params.get("msg"),
        **choices(svc),
    )


@router.get("/contas", response_class=HTMLResponse)
def accounts_page(request: Request):
    page_user(request)
    return _accounts_page(request)


@router.post("/contas", response_class=HTMLResponse)
async def accounts_submit(request: Request):
    page_user(request)
    form = {k: str(v) for k, v in (await request.form()).items()}
    svc = _svc(request)
    try:
        if form.get("acao") == "saldo":
            await write(
                svc.record_balance,
                account=form.get("conta", ""),
                amount=form.get("valor", ""),
                date=form.get("data") or None,
            )
            return back("/financas/contas", "Saldo registrado")
        editing = form.get("conta") or None
        if form.get("acao") in HISTORY_ACTIONS:
            message, fields = _history_change(form)
            await write(
                svc.save_account, account_id=editing, version=form.get("versao") or None, **fields
            )
            return back("/financas/contas", message)
        await write(
            svc.save_account,
            account_id=editing,
            name=form.get("nome"),
            kind=form.get("tipo") or None,
            space=form.get("espaco") or None,
            closing_day=day_number(form.get("fechamento", "")),
            due_day=day_number(form.get("vencimento", "")),
            active=(form.get("ativa") == "sim") if editing else None,
            institution=form.get("instituicao"),
            initials=form.get("sigla"),
            color=form.get("cor"),
            version=form.get("versao") or None,
        )
    except (FinanceError, StorageError) as exc:
        return _accounts_page(request, str(exc), 422)
    return back("/financas/contas", "Conta salva")


HISTORY_ACTIONS = ("ciclo", "tirar_ciclo", "espaco_desde", "tirar_espaco")


def _history_change(form: dict[str, str]) -> tuple[str, dict[str, Any]]:
    """(message, what to save) for one dated change of an account."""
    action, since = form["acao"], form.get("desde", "").strip()
    if not form.get("conta"):
        raise FinanceError("escolha a conta")
    if not since:
        raise FinanceError("diga desde quando vale")
    if action == "ciclo":
        return "Ciclo salvo", {
            "cycle_from": since,
            "closing_day": day_number(form.get("fechamento", "")),
            "due_day": day_number(form.get("vencimento", "")),
        }
    if action == "tirar_ciclo":
        return "Ciclo removido", {"remove_cycle": since}
    if action == "espaco_desde":
        return "Espaço salvo", {
            "space": form.get("espaco", "").strip().lower(),
            "space_from": since,
        }
    return "Mudança de espaço removida", {"remove_space": since}


def _categories_page(request: Request, error: str | None = None, status_code: int = 200):
    svc = _svc(request)
    try:
        svc.require()
    except FinanceError as exc:
        return failed(request, exc)
    return page(
        request,
        "financas_categorias.html",
        status_code,
        natures=NATURES,
        category_icons=looks.CATEGORY_ICONS,
        error=error,
        msg=request.query_params.get("msg"),
        **choices(svc),
    )


@router.get("/categorias", response_class=HTMLResponse)
def categories_page(request: Request):
    page_user(request)
    return _categories_page(request)


@router.post("/categorias", response_class=HTMLResponse)
async def categories_submit(request: Request):
    page_user(request)
    form = {k: str(v) for k, v in (await request.form()).items()}
    try:
        await write(
            _svc(request).save_category,
            category_id=form.get("id") or None,
            label=form.get("nome", ""),
            group=form.get("grupo", ""),
            nature=form.get("natureza", "despesa"),
            essential=form.get("essencial") == "sim",
            icon=form.get("icone"),
        )
    except (FinanceError, StorageError) as exc:
        return _categories_page(request, str(exc), 422)
    return back("/financas/categorias", "Categoria salva")


# ---- bank connections ------------------------------------------------------------

RENEWALS = (
    ("Renovar a autorização do Meu Pluggy", 335),  # it lasts a year
    ("Trocar o segredo do Pluggy", 165),  # it lasts 180 days
)


def _connections_page(request: Request, error: str | None = None, status_code: int = 200):
    svc = _svc(request)
    sync = request.app.state.services.finance_sync
    try:
        svc.require()
        default_since = sync.default_start().isoformat()
    except FinanceError as exc:
        return failed(request, exc)
    return page(
        request,
        "financas_conexoes.html",
        status_code,
        status=sync.status(),
        default_since=default_since,
        error=error,
        msg=request.query_params.get("msg"),
        **choices(svc),
    )


@router.get("/conexoes", response_class=HTMLResponse)
def connections_page(request: Request):
    page_user(request)
    return _connections_page(request)


@router.post("/conexoes", response_class=HTMLResponse)
async def connections_submit(request: Request):
    page_user(request)
    form = {k: str(v) for k, v in (await request.form()).items()}
    try:
        message = await anyio.to_thread.run_sync(_connection_action, request.app.state, form)
    except (FinanceError, StorageError) as exc:
        return _connections_page(request, str(exc), 422)
    return back("/financas/conexoes", message)


def _connection_action(state, form: dict[str, str]) -> str:
    svc, sync = state.services.finance, state.services.finance_sync
    svc.require()
    action, source = form.get("acao"), form.get("origem", "")
    if action == "buscar":
        result = sync.discover()
        _raise_errors(result)
        return "Contas atualizadas. Confirme as que quer importar"
    if action == "desligar":
        current = next((a for a in sync.status()["accounts"] if a["id"] == source), None)
        if not current or not current["account"]:
            raise FinanceError("esta conta não está ligada")
        sync.map_account(
            source, who=USER, account=current["account"], since=current["since"], active=False
        )
        return "Conta desligada. O que já foi importado continua"
    if action == "ligar":
        if reason := sync.blocked():
            raise FinanceError(reason)
        found = next((a for a in sync.status()["accounts"] if a["id"] == source), None)
        if not found:
            raise FinanceError("conta do banco não encontrada: busque as contas primeiro")
        since = parse_date(form.get("desde"), "desde").isoformat()
        account = form.get("conta")
        if not account:
            account = svc.save_account(
                who=USER,
                name=form.get("nome", ""),
                kind="cartao" if found["kind"] == "CREDIT" else "corrente",
                closing_day=day_number(form.get("fechamento", "")),
                due_day=day_number(form.get("vencimento", "")),
            )["id"]
        sync.map_account(source, who=USER, account=account, since=since)
        _create_renewal_tasks(state)
    elif action not in ("sincronizar", "aceitar"):
        raise FinanceError("ação desconhecida")
    result = sync.run(accept_removals=source if action == "aceitar" else None)
    _raise_errors(result)
    return (
        f"{result['added']} novos, {result['changed']} atualizados, {result['removed']} removidos"
    )


def _raise_errors(result: dict[str, Any]) -> None:
    if result["errors"]:
        raise FinanceError("; ".join(dict.fromkeys(result["errors"])))


def _create_renewal_tasks(state) -> None:
    tasks = state.tasks
    for title, days in RENEWALS:
        if state.db.query_one(
            "SELECT 1 FROM tasks WHERE title = ? AND status IN ('aberta', 'aguardando')", (title,)
        ):
            continue
        when = state.services.finance.today() + dt.timedelta(days=days)
        try:
            tasks.create(title, actor="app", when=when.isoformat())
        except (TaskError, StorageError) as exc:  # the connection matters more than the task
            log.warning("cannot create a renewal task: %s", type(exc).__name__)


# ---- review queue ----------------------------------------------------------------


def _queue_groups(rows: list[dict[str, Any]], known: dict[str, Any]) -> list[dict[str, Any]]:
    """The queue's groups: a category's suggestions, what is decided alone, then merchants."""
    groups: dict[tuple, dict[str, Any]] = {}
    for found in purchases(rows):
        row = found[0]
        if row["estado"] == DOUBT or row.get("alerta"):
            key = ("alone", row["id"])
        elif row["estado"] == SUGGESTED and row.get("categoria") in known:
            key = ("suggested", row["categoria"])
        else:
            # A row that doesn't say who was paid is never grouped with another.
            key = ("pending", suggest.merchant(row) or row["id"])
        shown = purchase_shown(found)
        group = groups.setdefault(
            key,
            {
                "kind": key[0],
                "title": row["titulo"] or "Sem descrição",
                "category": row.get("categoria") or "",
                "purchases": [],
                "cents": 0,
            },
        )
        group["cents"] += shown["cents"]
        category = row.get("categoria") or "" if key[0] != "pending" else ""
        group["purchases"].append(
            {
                **shown,
                "value": " ".join(f"{r['id']}|{r['versao']}|{category}" for r in found),
            }
        )
    order = {"suggested": 0, "alone": 1, "pending": 2}
    return sorted(groups.values(), key=lambda g: order[g["kind"]])


def _queue_pages(groups: list[dict[str, Any]]) -> list[tuple[int, list[dict[str, Any]]]]:
    """(offset in rows, groups) per page. A group is only cut past what one action accepts."""
    parts: list[tuple[int, dict[str, Any]]] = []
    for group in groups:
        chunk, size = [], 0
        for item in group["purchases"]:
            if chunk and size + item["count"] > BATCH_MAX:
                parts.append((size, _part(group, chunk)))
                chunk, size = [], 0
            chunk.append(item)
            size += item["count"]
        parts.append((size, _part(group, chunk)))
    pages: list[tuple[int, list[dict[str, Any]]]] = []
    offset, used = 0, 0
    for size, group in parts:
        if not pages or used + size > QUEUE_SIZE:
            pages.append((offset, []))
            used = 0
        pages[-1][1].append(group)
        used += size
        offset += size
    return pages


def _part(group: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
    return {**group, "purchases": items, "cents": sum(i["cents"] for i in items)}


def _review_page(
    request: Request,
    vista: str = "",
    inicio: int = 0,
    error: str | None = None,
    status_code: int = 200,
):
    svc = _svc(request)
    review = request.app.state.services.finance_review
    view = "historico" if vista == "historico" else ""
    try:
        found = review.screen(history=bool(view))
        rows, waiting = found["rows"], found["waiting"]
        flags, recent = found["flags"], found["recent"]
    except FinanceError as exc:
        return failed(request, exc)
    shown = choices(svc)
    pages = _queue_pages(_queue_groups(rows, shown["category_marks"])) or [(0, [])]
    index = max([i for i, (start, _) in enumerate(pages) if start <= inicio], default=0)
    start, groups = pages[index]
    by_kind: dict[str, list] = {"suggested": [], "alone": [], "pending": []}
    for group in groups:
        by_kind[group["kind"]].append(group)
    query = [("vista", view)] if view else []
    query += [("inicio", str(start))] if start else []
    return page(
        request,
        "financas_revisar.html",
        status_code,
        view=view,
        start=start,
        previous=pages[index - 1][0] if index else None,
        following=pages[index + 1][0] if index + 1 < len(pages) else None,
        here=f"/financas/revisar?{urlencode(query)}" if query else "/financas/revisar",
        waiting=waiting,
        review_count=waiting["recentes"],
        flags=flags,
        link_cards=found["links"][:QUEUE_SIZE],
        more_links=max(0, len(found["links"]) - QUEUE_SIZE),
        broken_links=found["broken"],
        recent=recent,
        suggested=by_kind["suggested"],
        checked=sum(len(g["purchases"]) for g in by_kind["suggested"]),
        alone=[p for g in by_kind["alone"] for p in g["purchases"]],
        pending=by_kind["pending"],
        today=svc.today(),
        error=error,
        msg=request.query_params.get("msg"),
        **shown,
    )


@router.get("/revisar", response_class=HTMLResponse)
def review_page(request: Request, vista: str = "", inicio: int = 0):
    page_user(request)
    return _review_page(request, vista, inicio)


@router.post("/revisar", response_class=HTMLResponse)
async def review_submit(request: Request):
    page_user(request)
    form = await request.form(max_fields=2000)
    items = []
    # One checkbox is one purchase: it may carry several installments.
    for value in (v for field in form.getlist("item") for v in str(field).split()):
        row_id, _, rest = value.partition("|")
        version, _, category = rest.partition("|")
        items.append({"id": row_id, "version": version, "category": category})
    action, category = str(form.get("acao", "")), str(form.get("categoria", ""))
    vista = "historico" if form.get("vista") == "historico" else ""
    typed_start = str(form.get("inicio", ""))
    inicio = int(typed_start) if re.fullmatch(r"[0-9]{1,6}", typed_start) else 0
    review = request.app.state.services.finance_review

    def act() -> tuple[str, dict[str, Any]]:
        if action == "aprovar":
            return "confirmados", review.approve(items, who=USER)
        if action == "escolher":
            return "confirmados", review.choose(items, category, who=USER)
        if action == "desfazer":
            return "voltaram para a fila", review.undo(items, who=USER)
        if action == "conferir" and len(items) == 1:
            return "conferidos", review.acknowledge(items[0], who=USER)
        raise FinanceError("ação desconhecida")

    try:
        done, result = await anyio.to_thread.run_sync(act)
    except (FinanceError, StorageError) as exc:
        return _review_page(request, vista, inicio, error=str(exc), status_code=422)
    if refused := result["refused"]:
        reasons = "; ".join(dict.fromkeys(r["reason"] for r in refused))
        error = f"{len(result['done'])} {done}. {len(refused)} não mudaram: {reasons}"
        return _review_page(request, vista, inicio, error=error, status_code=409)
    query = "vista=historico&" if vista else ""
    if inicio:
        query += f"inicio={inicio}&"
    message = quote(f"{len(result['done'])} {done}")
    return RedirectResponse(
        f"/financas/revisar?{query}msg={message}", status_code=303, headers=NO_STORE
    )


# ---- links -----------------------------------------------------------------------


def _link_action(linker, action: str, form) -> str:
    """One decision from a form. Each `vinculo` is both sides, as they were shown."""
    shown = [str(value).split("|", 5) for value in form.getlist("vinculo")]
    if not shown or any(len(parts) != 6 for parts in shown):
        raise FinanceError("escolha o que ligar")
    kind, source, version, target_version, category, target = shown[0]
    if action == "recusar":
        if any(parts[1:3] != [source, version] for parts in shown):
            raise FinanceError("recuse um lançamento por vez")
        linker.refuse(source, version, [parts[5] for parts in shown], who=USER)
        return "Sugestão recusada"
    if len(shown) != 1:
        raise FinanceError("um vínculo por vez")
    if action == "desfazer":
        linker.unlink(source, version, target, who=USER)
        return "Vínculo desfeito"
    if action != "ligar":
        raise FinanceError("ação desconhecida")
    if kind in links.OFFSETS:
        if form.get("tipo") in links.OFFSETS:
            kind = str(form.get("tipo"))
    elif form.get("categoria") is not None:
        category = str(form.get("categoria"))
    linker.link(kind, source, version, target, target_version, category, who=USER)
    return "Ligado e confirmado"


@router.post("/vinculos", response_class=HTMLResponse)
async def links_submit(request: Request):
    page_user(request)
    form = await request.form()
    vista = "historico" if form.get("vista") == "historico" else ""
    linker = request.app.state.services.finance_review.links
    action = str(form.get("acao", ""))
    try:
        message = await anyio.to_thread.run_sync(_link_action, linker, action, form)
    except (FinanceError, StorageError) as exc:
        return _review_page(request, vista, error=str(exc), status_code=422)
    return back(f"/financas/revisar{'?vista=historico' if vista else ''}", message)
