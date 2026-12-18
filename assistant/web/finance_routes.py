"""Finance pages. Everything goes through FinanceService and nothing is cacheable."""

from __future__ import annotations

import datetime as dt
import functools
import logging
import re
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlencode

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.datastructures import FormData

from ..finance import cards, links, looks, money, recurrences, suggest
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
    space_of,
)
from ..finance.purchases import purchases
from ..finance.review import BATCH_MAX, facts, rules_may_judge
from ..finance.service import USER
from ..storage.base import StorageError
from ..tasks.service import TaskError
from .finance_view import (
    accounts_shown,
    amount,
    bill_label,
    categories_shown,
    day_label,
    full_day,
    local_list,
    open_bill,
    purchase_shown,
    statement,
)
from .formatting import MONTHS, MONTHS_LONG
from .routes import NO_STORE, api_user, page_user, render, templates, theme_of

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
FIELDS_MAX = 4000  # a full page of Revisar: up to 200 purchases
PLACE = re.compile(r"[0-9a-f]{16}")
ALERTS = {
    "possivel_duplicata": "possível duplicata",
    "valor_alterado": "o banco mudou o valor",
    "valor_alterado_dividido": "o banco mudou o valor do que foi dividido",
}
log = logging.getLogger(__name__)
CLOSED_SHOWN = 3
PAGES = {  # the finance section a template belongs to
    "financas_cartoes.html": "cartoes",
    "financas_fatura.html": "cartoes",
    "financas_recorrencias.html": "recorrencias",
    "financas_recorrencia.html": "recorrencias",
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
    open_bill=open_bill,
    bill_label=bill_label,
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


@router.get("/cartoes", response_class=HTMLResponse)
def cards_page(request: Request, todas: int = 0):
    page_user(request)
    svc = _svc(request)
    try:
        derived = svc._derived()
        found = cards.statements(svc, derived)
    except FinanceError as exc:
        return failed(request, exc)
    today, several = svc.today(), len(svc.spaces(derived)) > 1
    shown = []
    for account_id, bills in found.items():
        account = derived.accounts[account_id]
        if not account["active"] and not bills:
            continue
        closed = [b for b in reversed(bills) if b.stage == cards.CLOSED]
        space = space_of(today.isoformat(), account["space"], account["spaces"])
        shown.append(
            {
                "account": account,
                "space": space if several else "",
                "open": next((b for b in bills if b.stage == cards.OPEN), None),
                "closed": closed if todas else closed[:CLOSED_SHOWN],
                "older": 0 if todas else len(closed[CLOSED_SHOWN:]),
                "future": [b for b in bills if b.stage == cards.FUTURE],
            }
        )
    return page(
        request,
        "financas_cartoes.html",
        cards=shown,
        today=today,
        msg=request.query_params.get("msg"),
        **choices(svc),
    )


def _bill_page(request: Request, ref: str, error: str | None = None, status_code: int = 200):
    svc = _svc(request)
    try:
        bill = cards.find(svc, ref)
    except FinanceError as exc:
        return failed(request, exc, 404)
    derived = svc._derived()
    items = svc.views(sorted(bill.rows, key=lambda r: (r["date"], r["id"]), reverse=True), derived)
    planned = [{**p, "row": svc.views([p["row"]], derived)[0]} for p in bill.planned]
    return page(
        request,
        "financas_fatura.html",
        status_code,
        bill=bill,
        items=items,
        planned=planned,
        paid_by=[svc.transaction(i) for i in bill.linked],
        spent=-sum(r["cents"] for r in bill.rows if r["cents"] < 0),
        credits=sum(r["cents"] for r in bill.rows if r["cents"] > 0),
        difference=money.to_stored(bill.difference),
        here=f"/financas/cartoes/{ref}",
        today=svc.today(),
        error=error,
        msg=request.query_params.get("msg"),
        **choices(svc),
    )


@router.get("/cartoes/{ref}", response_class=HTMLResponse)
def bill_page(request: Request, ref: str):
    page_user(request)
    return _bill_page(request, ref)


@router.post("/cartoes/{ref}", response_class=HTMLResponse)
async def bill_submit(request: Request, ref: str):
    page_user(request)
    form = {k: str(v) for k, v in (await request.form()).items()}
    undo = form.get("acao") == "desfazer"
    try:
        await write(
            functools.partial(cards.accept, _svc(request)),
            ref=ref,
            difference=form.get("diferenca", ""),
            note=form.get("nota", ""),
            undo=undo,
        )
    except (FinanceError, StorageError) as exc:
        return _bill_page(request, ref, str(exc), 422)
    return back(
        f"/financas/cartoes/{ref}",
        "A diferença voltou a aparecer" if undo else "Diferença aceita",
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
        "today": svc.today(),
        "waiting": found["waiting"],
        "flags": found["flags"],
        "shown": [purchase_shown(p) for p in found["purchases"]],
        "bill": cards.next_bill(svc),
        "due_soon": recurrences.due_soon(svc),
        **choices(svc),
    }
    return templates.TemplateResponse(request, "_financas_resumo.html", ctx, headers=NO_STORE)


async def _resuggest(request: Request) -> None:
    """A recurrence changes what is suggested for the rows still open."""
    review = request.app.state.services.finance_review
    await anyio.to_thread.run_sync(review.refresh_suggestions)


def _recurrences_page(request: Request, error: str | None = None, status_code: int = 200):
    svc = _svc(request)
    try:
        confirmed = recurrences.status(svc)
        found = recurrences.suggested(svc)
    except FinanceError as exc:
        return failed(request, exc)
    task = svc.db.query_one(
        "SELECT path FROM tasks WHERE title = ? AND status IN ('aberta', 'aguardando')",
        (recurrences.TASK_TITLE,),
    )
    return page(
        request,
        "financas_recorrencias.html",
        status_code,
        confirmed=confirmed,
        suggestions=found,
        periods=recurrences.PERIODS,
        task_title=recurrences.TASK_TITLE,
        has_task=bool(task),
        today=svc.today(),
        error=error,
        msg=request.query_params.get("msg"),
        **choices(svc),
    )


@router.get("/recorrencias", response_class=HTMLResponse)
def recurrences_page(request: Request):
    page_user(request)
    return _recurrences_page(request)


@router.post("/recorrencias", response_class=HTMLResponse)
async def recurrences_submit(request: Request):
    page_user(request)
    form = {k: str(v) for k, v in (await request.form()).items()}
    svc = _svc(request)
    action, target = form.get("acao"), form.get("id", "")
    try:
        if action == "tarefa":
            tasks = request.app.state.services.tasks
            await anyio.to_thread.run_sync(recurrences.monthly_task, tasks, svc.today())
            return back("/financas/recorrencias", "Lembrete mensal criado")
        if action == "criar":
            made = await write(functools.partial(recurrences.save, svc), transaction_id=target)
            await _resuggest(request)
            return back(f"/financas/recorrencias/{made.id}", "Recorrência criada: confira")
        if action not in ("confirmar", "ignorar"):
            raise FinanceError("ação desconhecida")
        situation = recurrences.IGNORED if action == "ignorar" else None
        await write(
            functools.partial(recurrences.save, svc),
            suggestion_id=target,
            situation=situation,
        )
        await _resuggest(request)
    except (FinanceError, TaskError, StorageError) as exc:
        return _recurrences_page(request, str(exc), 422)
    message = "Sugestão ignorada" if situation else "Recorrência confirmada"
    return back("/financas/recorrencias", message)


def _recurrence_page(
    request: Request, recurrence_id: str, error: str | None = None, status_code: int = 200
):
    svc = _svc(request)
    try:
        item = recurrences.get(svc, recurrence_id)
    except FinanceError as exc:
        return failed(request, exc, 404)
    today = svc.today()
    found = recurrences.occurrences(item, recurrences.rows(svc), today, svc.runtime.holidays)
    return page(
        request,
        "financas_recorrencia.html",
        status_code,
        item=item,
        occurrences=found,
        periods=recurrences.PERIODS,
        low=amount(item.low).lstrip("+"),
        high=amount(item.high).lstrip("+"),
        months=MONTHS_LONG,
        today=today,
        error=error,
        msg=request.query_params.get("msg"),
        **choices(svc),
    )


@router.get("/recorrencias/{recurrence_id}", response_class=HTMLResponse)
def recurrence_page(request: Request, recurrence_id: str):
    page_user(request)
    return _recurrence_page(request, recurrence_id)


@router.post("/recorrencias/{recurrence_id}", response_class=HTMLResponse)
async def recurrence_submit(request: Request, recurrence_id: str):
    page_user(request)
    form = {k: str(v) for k, v in (await request.form()).items()}
    svc = _svc(request)

    def number(key: str) -> int | None:
        value = form.get(key, "").strip()
        return int(value) if value.isdecimal() else None

    try:
        await write(
            functools.partial(recurrences.save, svc),
            recurrence_id=recurrence_id,
            name=form.get("nome"),
            period=form.get("periodicidade"),
            day=number("dia"),
            month=number("mes"),
            low=money.parse_input(form.get("minimo", "")),
            high=money.parse_input(form.get("maximo", "")),
            category=form.get("categoria", ""),
            situation=form.get("situacao"),
        )
    except (FinanceError, money.MoneyError, StorageError) as exc:
        return _recurrence_page(request, recurrence_id, str(exc), 422)
    await _resuggest(request)
    return back("/financas/recorrencias", "Recorrência salva")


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
        logos=looks.LOGO_PICTURES,
        picture=looks.picture,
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
            logo=form.get("logo"),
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


def _kind(row: dict[str, Any], known: dict[str, Any]) -> str:
    if row["estado"] == DOUBT or row.get("alerta"):
        return "alone"
    if row["estado"] == SUGGESTED and row.get("categoria") in known:
        return "suggested"
    return "pending"


def _on_screen(found: list[dict[str, Any]], kind: str, key: str = "") -> dict[str, Any]:
    """A purchase on Revisar, with what the page's script needs to decide and restore it."""
    first = found[0]
    category = (first.get("categoria") or "") if kind == "suggested" else ""
    return {
        **purchase_shown(found),
        "key": key or first["id"],
        "kind": kind,
        "category": category,
        # id|version|facts|only a rule judged it
        "rows": " ".join(
            f"{r['id']}|{r['versao']}|{facts(r)}|{int(rules_may_judge(r))}" for r in found
        ),
        "value": " ".join(f"{r['id']}|{r['versao']}|{category}" for r in found),
        "saved": " ".join(f"{r['id']}|{r['versao']}|{r.get('categoria') or ''}" for r in found),
    }


def _queue_groups(rows: list[dict[str, Any]], known: dict[str, Any]) -> list[dict[str, Any]]:
    """The queue's groups: a category's suggestions, what is decided alone, then merchants."""
    groups: dict[tuple, dict[str, Any]] = {}
    for found in purchases(rows):
        row = found[0]
        kind = _kind(row, known)
        if kind == "alone":
            key = (kind, row["id"])
        elif kind == "suggested":
            key = (kind, row["categoria"])
        else:
            # A row that doesn't say who was paid is never grouped with another.
            key = (kind, suggest.merchant(row) or row["id"])
        group = groups.setdefault(
            key,
            {
                "kind": kind,
                "title": row["titulo"] or "Sem descrição",
                "category": row.get("categoria") or "",
                "purchases": [],
                "cents": 0,
            },
        )
        shown = _on_screen(found, kind)
        group["cents"] += shown["cents"]
        group["purchases"].append(shown)
    order = {"suggested": 0, "alone": 1, "pending": 2}
    return sorted(groups.values(), key=lambda g: order[g["kind"]])


def _first_page(groups: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """(what fits on one page, whether more follows). A group is only cut past what one
    action accepts."""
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
    fitting, used = [], 0
    for size, group in parts:
        if fitting and used + size > QUEUE_SIZE:
            break
        fitting.append(group)
        used += size
    return fitting, len(fitting) < len(parts)


def _part(group: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
    return {**group, "purchases": items, "cents": sum(i["cents"] for i in items)}


def _here(view: str, after: str = "") -> str:
    query = [("vista", view)] if view else []
    query += [("depois", after)] if after else []
    return f"/financas/revisar?{urlencode(query)}" if query else "/financas/revisar"


def _review_page(
    request: Request,
    vista: str = "",
    depois: str = "",
    error: str | None = None,
    status_code: int = 200,
    posted: FormData | None = None,
):
    svc = _svc(request)
    review = request.app.state.services.finance_review
    view = "historico" if vista == "historico" else ""
    msg = request.query_params.get("msg")
    try:
        found = review.screen(history=bool(view))
        rows, waiting = found["rows"], found["waiting"]
        flagged, recent = found["flags"], found["recent"]
    except FinanceError as exc:
        return failed(request, exc)
    before, seen, after = None, set(), ""
    if depois:
        if place := review.place(depois):
            (before, seen), after = place, depois
        else:
            msg = "A fila recomeçou do início."
    shown = choices(svc)
    left = [r for r in rows if r["id"] not in seen]
    groups, more = _first_page(_queue_groups(left, shown["category_marks"]))
    following = None
    if more:
        ids = {
            r.partition("|")[0] for g in groups for p in g["purchases"] for r in p["rows"].split()
        }
        following = _here(view, review.keep_place(after, seen | ids))
    by_kind: dict[str, list] = {"suggested": [], "alone": [], "pending": []}
    for group in groups:
        by_kind[group["kind"]].append(group)
    chosen, checked = {}, None
    if posted is not None:
        # After an error the form comes back as it was sent.
        fields = [(name, str(value)) for name, value in posted.multi_items()]
        chosen = {k.removeprefix("categoria."): v for k, v in fields if k.startswith("categoria.")}
        checked = {v for k, v in fields if k.startswith("item.")}
    return page(
        request,
        "financas_revisar.html",
        status_code,
        view=view,
        after=after,
        previous=_here(view, before) if before is not None else None,
        following=following,
        here=_here(view, after),
        waiting=waiting,
        review_count=waiting["recentes"],
        flags=[_on_screen([r], "flag", f"c:{r['id']}") for r in flagged],
        **_link_context(found["links"], found["broken"]),
        recent=recent,
        suggested=by_kind["suggested"],
        alone=[p for g in by_kind["alone"] for p in g["purchases"]],
        pending=by_kind["pending"],
        chosen=chosen,
        checked=checked,
        today=svc.today(),
        error=error,
        msg=msg,
        **shown,
    )


def _link_context(cards: list[dict[str, Any]], broken: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "link_cards": cards[:QUEUE_SIZE],
        "more_links": max(0, len(cards) - QUEUE_SIZE),
        "broken_links": broken,
    }


def _links_html(request: Request, vista: str, depois: str) -> str:
    """The links of the page, as they are now. They are only on the first page."""
    if depois:
        return ""
    svc, review = _svc(request), request.app.state.services.finance_review
    return templates.env.get_template("_financas_vinculos.html").render(
        view=vista,
        here=_here(vista),
        today=svc.today(),
        theme=theme_of(request),
        **_link_context(review.links.suggested(history=bool(vista)), review.links.flagged()),
        **choices(svc),
    )


def _waiting(review) -> dict[str, int]:
    return {"recentes": review.to_review(), "historico": review.to_review(history=True)}


@router.get("/revisar", response_class=HTMLResponse)
def review_page(request: Request, vista: str = "", depois: str = ""):
    page_user(request)
    return _review_page(request, vista, depois)


def _parsed(values: list[str]) -> list[dict[str, Any]]:
    """`id|version|category` each, several in one value for installments."""
    items = []
    for value in (v for field in values for v in field.split()):
        row_id, _, rest = value.partition("|")
        version, _, category = rest.partition("|")
        items.append({"id": row_id, "version": version, "category": category})
    return items


def _decided_items(values: list[str], pick: str) -> list[dict[str, Any]]:
    items = []
    for item in _parsed(values):
        if category := pick or item["category"]:
            items.append({**item, "category": category, "picked": bool(pick)})
    return items


def _action(review, form: FormData) -> tuple[str, list[dict[str, Any]], Callable[[], dict]]:
    """(what it did, in words; the rows it names; the call), from a button of Revisar.

    The form has `item.<key>` for what is checked, `categoria.<key>` for what was picked and
    `linha.<key>` for a row with a button of its own, where a key is a purchase or a group."""

    def values(name: str) -> list[str]:
        return [str(v) for v in form.getlist(name)]

    if "acao" in form:  # an action by its name
        action, category = str(form["acao"]), str(form.get("categoria", ""))
        items = _parsed(values("item"))
        if action == "aprovar":
            return "confirmados", items, lambda: review.approve(items, who=USER)
        if action == "escolher":
            return "confirmados", items, lambda: review.choose(items, category, who=USER)
        if action == "desfazer":
            return "voltaram para a fila", items, lambda: review.undo(items, who=USER)
        if action == "conferir" and len(items) == 1:
            return "conferidos", items, lambda: review.acknowledge(items[0], who=USER)
        raise FinanceError("ação desconhecida")
    if "conferir" in form:
        items = _parsed(values("conferir"))
        if len(items) != 1:
            raise FinanceError("confira um alerta por vez")
        return "conferidos", items, lambda: review.acknowledge(items[0], who=USER)
    if "desfazer" in form:
        items = _parsed(values("desfazer"))
        return "voltaram para a fila", items, lambda: review.undo(items, who=USER)
    alone, items = False, []
    if "opcao" in form or "so" in form:
        if "opcao" in form:
            pick, _, key = str(form["opcao"]).partition(" ")
        else:
            key = str(form["so"])
            pick = str(form.get(f"categoria.{key}", ""))
        alone = True
        items = _decided_items(values(f"linha.{key}") or values(f"item.{key}"), pick)
    else:
        for name, value in form.multi_items():
            if name.startswith("item."):
                pick = str(form.get(f"categoria.{name.removeprefix('item.')}", ""))
                items += _decided_items([str(value)], pick)
    if not items:
        raise FinanceError("escolha a categoria ou marque uma sugestão antes de confirmar")
    return "confirmados", items, lambda: review.confirm(items, who=USER, alone=alone)


@router.post("/revisar", response_class=HTMLResponse)
async def review_submit(request: Request):
    """A button of Revisar. The page's script asks for JSON and stays where it is."""
    in_place = "application/json" in request.headers.get("accept", "")
    if in_place:
        try:
            api_user(request)
        except HTTPException as exc:
            return JSONResponse({"erro": exc.detail}, exc.status_code, headers=NO_STORE)
    else:
        page_user(request)
    form = await request.form(max_fields=FIELDS_MAX)
    vista = "historico" if form.get("vista") == "historico" else ""
    depois = str(form.get("depois", ""))
    depois = depois if PLACE.fullmatch(depois) else ""
    review = request.app.state.services.finance_review

    def act() -> tuple[str, dict[str, Any], dict[str, Any] | None]:
        done, items, call = _action(review, form)
        result = call()
        if not in_place:
            return done, result, None
        touched = {item["id"] for item in items}
        return done, result, _in_place(request, form, vista, depois, touched, result)

    try:
        done, result, answer = await anyio.to_thread.run_sync(act)
    except (FinanceError, StorageError) as exc:
        if in_place:
            return JSONResponse({"erro": str(exc)}, 422, headers=NO_STORE)
        return _review_page(request, vista, depois, str(exc), 422, form)
    if answer is not None:
        return JSONResponse(answer, headers=NO_STORE)
    if refused := result["refused"]:
        reasons = "; ".join(dict.fromkeys(r["reason"] for r in refused))
        error = f"{len(result['done'])} {done}. {len(refused)} não mudaram: {reasons}"
        return _review_page(request, vista, depois, error, 409, form)
    here = _here(vista, depois)
    return back(here, f"{len(result['done'])} {done}")


def _in_place(
    request: Request,
    form: FormData,
    vista: str,
    depois: str,
    touched: set[str],
    result: dict[str, Any],
) -> dict[str, Any]:
    """What changed on the screen: the rows of this action, as they are now, and those
    where only a rule's suggestion changed, so their next confirmation isn't refused.
    What someone else changed is left as shown, and refused when it is decided."""
    svc, review = _svc(request), request.app.state.services.finance_review
    screen = []
    for field in form.getlist("tela"):  # key, then id|version|facts of each row shown
        key, *entries = str(field).split() or [""]
        seen = [parts for entry in entries if len(parts := entry.split("|")) >= 3]
        if key and seen:
            screen.append((key, seen))
    now = review.current(parts[0] for _, seen in screen for parts in seen)
    marks = categories_shown(svc.categories())
    changed = []
    for key, seen in screen:
        ids = [parts[0] for parts in seen]
        if touched.isdisjoint(ids):
            found = [now.get(i, (None, False)) for i in ids]
            if not all(
                live and facts(row) == parts[2] and rules_may_judge(row)
                for (row, live), parts in zip(found, seen, strict=True)
            ):
                continue
            if all(r["versao"] == parts[1] for (r, _), parts in zip(found, seen, strict=True)):
                continue
        changed.append(_as_it_is(key, ids, now, marks))
    html = templates.env.get_template("_revisar_resposta.html").render(
        changed=changed,
        recent=review.recent(),
        view=vista,
        here=_here(vista, depois),
        today=svc.today(),
        chosen={},
        theme=theme_of(request),
        checked=set(),  # whatever just appeared waits unchecked
        **choices(svc),
    )
    return {
        "feitos": [row["id"] for row in result["done"]],
        "recusados": {r["id"]: r["reason"] for r in result["refused"]},
        "contagens": _waiting(review),
        "html": html,
        "vinculos": _links_html(request, vista, depois),
    }


def _as_it_is(key: str, ids: list[str], now: dict, known: dict[str, Any]) -> dict[str, Any]:
    """A purchase that was on the screen, as it is now."""
    gone = {"key": key, "kind": "gone", "rows": " ".join(f"{i}|||0" for i in ids), "cents": 0}
    if key.startswith("c:"):
        row, _ = now.get(ids[0], (None, False))
        if row is None or row.get("status_banco") == REMOVED:
            return gone
        return _on_screen([row], "flag" if row.get("alerta") else "checked", key)
    found = [now[i][0] for i in ids if i in now and now[i][1]]
    if not found:
        return gone
    waiting = [r for r in found if r["estado"] != CONFIRMED]
    if not waiting:
        return _on_screen(found, "done", key)
    kind = _kind(waiting[0], known)
    if len({(r["estado"], r.get("categoria") or "") for r in waiting}) > 1:
        kind = "pending"  # installments that now differ: nothing is suggested for the purchase
    return {**_on_screen(waiting, kind, key), "confirmed": len(found) - len(waiting)}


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


def _sides(form: FormData) -> set[str]:
    """Every row a link form names, on either side."""
    found = set()
    for value in form.getlist("vinculo"):
        parts = str(value).split("|", 5)
        if len(parts) == 6:
            found |= {parts[1], parts[5]}
    return found


@router.post("/vinculos", response_class=HTMLResponse)
async def links_submit(request: Request):
    """A button of a link. Revisar's script asks for JSON and stays where it is."""
    in_place = "application/json" in request.headers.get("accept", "")
    if in_place:
        try:
            api_user(request)
        except HTTPException as exc:
            return JSONResponse({"erro": exc.detail}, exc.status_code, headers=NO_STORE)
    else:
        page_user(request)
    form = await request.form(max_fields=FIELDS_MAX)
    vista = "historico" if form.get("vista") == "historico" else ""
    depois = str(form.get("depois", ""))
    depois = depois if PLACE.fullmatch(depois) else ""
    linker = request.app.state.services.finance_review.links
    action = str(form.get("acao", ""))

    def act() -> tuple[str, dict[str, Any] | None]:
        refused = []
        try:
            message = _link_action(linker, action, form)
        except (FinanceError, StorageError) as exc:
            if not in_place:
                raise
            # Answered like a decision: the screen gets the link as it is now.
            message, refused = "", [{"id": i, "reason": str(exc)} for i in _sides(form)]
        if not in_place:
            return message, None
        touched = _sides(form)
        result = {"done": [] if refused else [{"id": i} for i in touched], "refused": refused}
        answer = _in_place(request, form, vista, depois, touched, result)
        if message and action != "ligar":  # rows it frees aren't added to the queue in place
            message += ". O que volta para a fila aparece ao recarregar a página"
        return message, answer | {"mensagem": message}

    try:
        message, answer = await anyio.to_thread.run_sync(act)
    except (FinanceError, StorageError) as exc:
        if in_place:
            return JSONResponse({"erro": str(exc)}, 422, headers=NO_STORE)
        return _review_page(request, vista, error=str(exc), status_code=422)
    if answer is not None:
        return JSONResponse(answer, headers=NO_STORE)
    return back(f"/financas/revisar{'?vista=historico' if vista else ''}", message)
