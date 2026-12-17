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
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from ..finance import looks, money, suggest
from ..finance.model import (
    ACCOUNT_KINDS,
    DOUBT,
    NATURES,
    STATES,
    SUGGESTED,
    FinanceError,
    add_months,
    parse_date,
    parse_month,
)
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
    statement,
)
from .formatting import MONTHS
from .routes import page_user, render, templates

NO_STORE = {"Cache-Control": "no-store"}
PAGE_SIZE = 500  # a whole month, so each day's total is whole
QUEUE_SIZE = 100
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


templates.env.filters["brl"] = money.brl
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
        ctx.setdefault(
            "review_count", request.app.state.services.finance_review.counts()["recentes"]
        )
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
    categoria: str = "",
    estado: str = "",
    q: str = "",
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
            category=categoria or None,
            state=estado or None,
            text=q.strip() or None,
            limit=PAGE_SIZE,
            offset=inicio,
        )
        totals = svc.totals(month, conta or None)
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
        filters={"conta": conta, "categoria": categoria, "estado": estado, "q": q},
        msg=request.query_params.get("msg"),
        **shown,
    )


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
    return RedirectResponse(
        f"/financas?mes={row['competencia']}&msg={quote('Lançamento criado')}",
        status_code=303,
        headers=NO_STORE,
    )


def _detail_page(
    request: Request,
    row_id: str,
    error: str | None = None,
    status_code: int = 200,
    volta: str | None = None,
):
    svc = _svc(request)
    try:
        svc.require()
        row = svc.transaction(row_id)
    except FinanceError as exc:
        return failed(request, exc, 404)
    return page(
        request,
        "financas_item.html",
        status_code,
        row=row,
        volta=local_list(volta) or f"/financas?mes={row['competencia']}",
        amount=money.to_stored(abs(row["centavos"])).replace(".", ","),
        split=svc.has_parts(row_id),
        error=error,
        msg=request.query_params.get("msg"),
        **choices(svc),
    )


@router.get("/l/{row_id}", response_class=HTMLResponse)
def detail(request: Request, row_id: str, volta: str = ""):
    page_user(request)
    return _detail_page(request, row_id, volta=volta)


@router.post("/l/{row_id}", response_class=HTMLResponse)
async def detail_submit(request: Request, row_id: str):
    page_user(request)
    form = {k: str(v) for k, v in (await request.form()).items()}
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
        elif action == "remover":
            await write(svc.update_transaction, transaction_id=row_id, version=version, remove=True)
            return back(volta or "/financas", "Lançamento removido dos totais")
        else:
            raise FinanceError("ação desconhecida")
    except (FinanceError, StorageError) as exc:
        return _detail_page(request, row_id, str(exc), 422, volta)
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
        )
    except (FinanceError, StorageError) as exc:
        return _accounts_page(request, str(exc), 422)
    return back("/financas/contas", "Conta salva")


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


def _groups(items: list[dict[str, Any]], key) -> list[dict[str, Any]]:
    groups: dict[Any, dict[str, Any]] = {}
    for row in items:
        group = groups.setdefault(
            key(row),
            {
                "title": row.get("descricao") or "Sem descrição",
                "category": row.get("categoria") or "",
                "rows": [],
            },
        )
        group["rows"].append(row)
    return list(groups.values())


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
        rows = review.queue(history=bool(view), limit=QUEUE_SIZE, offset=inicio)
        counts, flags, recent = review.counts(), review.flags(), review.recent()
    except FinanceError as exc:
        return failed(request, exc)
    suggested, alone, pending = [], [], []
    for row in rows["items"]:
        if row["estado"] == DOUBT or row.get("alerta"):
            alone.append(row)
        elif row["estado"] == SUGGESTED and row.get("categoria"):
            suggested.append(row)
        else:
            pending.append(row)

    def merchant(row):
        # A row that doesn't say who was paid is never grouped with another.
        return suggest.merchant(row) or row["id"]

    def suggestion(row):
        return (row["categoria"], merchant(row) if view else None)

    return page(
        request,
        "financas_revisar.html",
        status_code,
        view=view,
        rows=rows,
        counts=counts,
        flags=flags,
        recent=recent,
        alone=alone,
        suggested=_groups(suggested, suggestion),
        pending=_groups(pending, merchant),
        error=error,
        msg=request.query_params.get("msg"),
        **choices(svc),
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
    for value in form.getlist("item"):
        row_id, _, rest = str(value).partition("|")
        version, _, category = rest.partition("|")
        items.append({"id": row_id, "version": version, "category": category})
    action, category = str(form.get("acao", "")), str(form.get("categoria", ""))
    vista = "historico" if form.get("vista") == "historico" else ""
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
        return _review_page(request, vista, error=str(exc), status_code=422)
    if refused := result["refused"]:
        reasons = "; ".join(dict.fromkeys(r["reason"] for r in refused))
        error = f"{len(result['done'])} {done}. {len(refused)} não mudaram: {reasons}"
        return _review_page(request, vista, error=error, status_code=409)
    query = "vista=historico&" if vista else ""
    message = quote(f"{len(result['done'])} {done}")
    return RedirectResponse(
        f"/financas/revisar?{query}msg={message}", status_code=303, headers=NO_STORE
    )
