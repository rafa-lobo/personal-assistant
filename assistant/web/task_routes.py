"""Task screens, task actions, push subscription and PWA files."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from markupsafe import escape
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from ..auth.microsoft import safe_next
from ..storage.base import StorageError, VersionConflict
from ..tasks import board
from ..tasks.planning import CATEGORIES, parse_day
from ..tasks.service import TaskError, TaskService
from ..tasks.transitions import row_token
from .assets import STATIC, static_version
from .routes import NO_STORE, api_user, page_user, render, templates, today_context
from .task_form import (
    INTERVAL_UNITS,
    NAG_CHOICES,
    REPEAT_KINDS,
    WEEKDAY_NAMES,
    WEEKDAYS,
    FormError,
    TaskForm,
    clock_text,
    describe_repeat,
    place_choices,
    with_current,
)
from .task_view import (
    capital,
    day_choices,
    deadline_badge,
    deadline_heading,
    plan_day_name,
    plans_badges,
    readable_history,
    reminder_label,
    where_color,
    where_label,
)

router = APIRouter()
OTHER_VIEWS = {
    "aguardando": ("Aguardando", "waiting"),
    "recorrentes": ("Recorrentes", "recurring"),
    "feitas": ("Feitas", "done"),
}
NOTIFICATION_MESSAGES = {
    "done": "Concluída",
    "resolved": "Resolvida",
    "snooze1h": "Adiada 1 hora",
    "still_waiting": "Contagem reiniciada",
}
MESSAGES = {
    "complete": "Concluída",
    "undo": "Conclusão desfeita: planejada para hoje",
    "plan": "Dia planejado",
    "move": "Planejamento movido",
    "replan": "Replanejada",
    "cancel_plan": "Planejamento cancelado",
    "cancel": "Tarefa cancelada",
    "resume": "Tarefa retomada",
    "waiting": "Marcada como aguardando",
    "still_waiting": "Contagem reiniciada",
    "snooze1h": "Lembrete adiado 1 hora",
    "tomorrow": "Lembrete adiado para amanhã",
    "snooze_to": "Lembrete adiado",
    "categoria": "Categoria salva",
    "prazo": "Prazo salvo",
    "titulo": "Título salvo",
    "onde": "Projeto ou área salvo",
    "descricao": "Descrição salva",
    "lembrete": "Lembrete salvo",
    "repeticao": "Repetição salva",
    "insistencia": "Insistência salva",
}
# The page's script sends it and gets JSON. Without script every form is a plain one.
FROM_SCRIPT = "X-Task-Request"
WRITE_ERRORS = (TaskError, FormError, StorageError)


def failure(exc: Exception) -> str:
    if isinstance(exc, VersionConflict):
        return "a tarefa mudou enquanto salvava; tente de novo"
    if isinstance(exc, StorageError):
        return f"não foi possível salvar; tente de novo ({exc})"
    return str(exc)


templates.env.globals.update(
    describe_repeat=describe_repeat,
    deadline_badge=deadline_badge,
    deadline_heading=deadline_heading,
    plans_badges=plans_badges,
    plan_day_name=plan_day_name,
    reminder_label=reminder_label,
    readable_history=readable_history,
    occurrence_of=row_token,
    can_replan=board.can_replan,
    late_plans=board.late_plans,
    category_labels=CATEGORIES,
    where_of=lambda request, task: where_label(task, request.app.state.services.runtime.config),
    where_color_of=lambda request, task: where_color(task, request.app.state.db),
)


def _svc(request: Request):
    return request.app.state.tasks


def _today(request: Request) -> dt.date:
    return _svc(request).now().date()


def _record_notification_action(
    request: Request, task_id: str, action: str, occurrence: str
) -> None:
    db = request.app.state.db
    row = db.query_one(
        "SELECT n.id FROM notifications n JOIN reminder_occurrences o ON o.id = n.occurrence_id"
        " WHERE n.task_id = ? AND o.due_at = ? AND n.action IS NULL"
        " ORDER BY n.sent_at DESC LIMIT 1",
        (task_id, occurrence),
    )
    if row:
        db.execute(
            "UPDATE notifications SET action = ?, action_at = ? WHERE id = ?",
            (action, dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), row["id"]),
        )


# ---- PWA files -------------------------------------------------------------


@router.get("/sw.js", include_in_schema=False)
def service_worker():
    body = (STATIC / "sw.js").read_text(encoding="utf-8").replace("__VERSION__", static_version())
    return Response(
        body,
        media_type="text/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@router.get("/manifest.webmanifest", include_in_schema=False)
def manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@router.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC / "icons" / "icon-192.png", media_type="image/png")


# ---- task screens ----------------------------------------------------------


def _page(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    ctx.setdefault("nav", "tarefas")
    response = render(
        request,
        name,
        msg=request.query_params.get("msg"),
        error=request.query_params.get("erro"),
        **ctx,
    )
    response.headers.update(NO_STORE)
    return response


@router.get("/tarefas", response_class=HTMLResponse)
def tasks_page(request: Request, f: str | None = None):
    page_user(request)
    if f in OTHER_VIEWS:  # addresses from before the sections
        return RedirectResponse(f"/tarefas/outras?f={f}", status_code=303)
    if f == "proximas":
        return RedirectResponse("/tarefas/prazos", status_code=303)
    return _page(request, "tarefas.html", tab="hoje", **today_context(_svc(request)))


@router.get("/tarefas/prazos", response_class=HTMLResponse)
def deadlines_page(request: Request):
    page_user(request)
    svc = _svc(request)
    return _page(
        request,
        "tarefas_prazos.html",
        tab="prazos",
        groups=svc.deadline_board(),
        tasks_today=_today(request),
        tz_name=str(svc.runtime.tz),
    )


@router.get("/tarefas/lembretes", response_class=HTMLResponse)
def reminders_page(request: Request):
    page_user(request)
    svc = _svc(request)
    return _page(
        request,
        "tarefas_lembretes.html",
        tab="lembretes",
        reminders=svc.reminder_board(),
        routines=svc.rows("t.form IS NOT NULL AND t.status = 'aberta'"),
        tasks_today=_today(request),
        tz_name=str(svc.runtime.tz),
    )


@router.get("/tarefas/outras", response_class=HTMLResponse)
def other_tasks_page(request: Request, f: str = "aguardando"):
    page_user(request)
    if f not in OTHER_VIEWS:
        f = "aguardando"
    svc = _svc(request)
    return _page(
        request,
        "tarefas_outras.html",
        tab="outras",
        views=OTHER_VIEWS,
        current=f,
        found=svc.list(OTHER_VIEWS[f][1]),
        tasks_today=_today(request),
        tz_name=str(svc.runtime.tz),
    )


@router.get("/tarefas/nova")
def new_task_page(request: Request, dia: str | None = None):
    """Where "+" leads without script: the quick add, focused."""
    page_user(request)
    query = {"nova": "1"}
    if dia is not None:
        query["dia"] = dia
    return RedirectResponse(f"/tarefas?{urlencode(query)}", status_code=303)


def _back(request: Request, form, fallback: str, **said: str) -> RedirectResponse:
    parts = urlsplit(safe_next(str(form.get("volta") or "")) or fallback)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k == "f"]
    query += [(k, v) for k, v in said.items() if v]
    path = quote(parts.path, safe="/")
    if not path.startswith("/") or path.startswith("//"):
        path = fallback
    return RedirectResponse(f"{path}?{urlencode(query)}", status_code=303)


def _refused(request: Request, form, fallback: str, exc: Exception):
    text = capital(failure(exc))
    if request.headers.get(FROM_SCRIPT):
        return JSONResponse({"ok": False, "message": text}, status_code=422)
    return _back(request, form, fallback, erro=text)


@router.post("/tarefas/nova")
async def quick_add(request: Request):
    """A title is enough: category Geral, planned for today, no reminder."""
    page_user(request)
    form = await request.form()
    svc = _svc(request)

    def create():
        title = str(form.get("titulo") or "")
        if form.get("recorrente"):
            repeat = str(form.get("repetir") or "").strip()
            interval = str(form.get("intervalo_apos_conclusao") or "").strip()
            if not (repeat or interval):
                raise TaskError("informe uma regra de repetição ou um intervalo após concluir")
            when = f"{form.get('quando') or ''} {form.get('hora') or ''}".strip()
            result = svc.create(
                title,
                actor="app",
                when=when or None,
                repeat=repeat or None,
                interval_after_done=interval or None,
            )
            return result, "Tarefa recorrente criada"
        raw_day = str(form.get("dia") or "")
        if form.get("sem_dia"):
            planned, message = [], "Tarefa criada sem dia"
        elif raw_day:
            try:
                day = parse_day(raw_day, "dia do planejamento")
            except ValueError as exc:
                raise TaskError(str(exc)) from None
            planned, message = [day], f"Tarefa criada para {day:%d/%m/%Y}"
        else:
            planned, message = None, "Tarefa criada para hoje"
        return svc.create(title, actor="app", planned_days=planned), message

    try:
        made, message = await run_in_threadpool(create)
    except WRITE_ERRORS as exc:
        return _refused(request, form, "/tarefas", exc)
    if request.headers.get(FROM_SCRIPT):
        return JSONResponse({"ok": True, "message": message, "id": made.task_id})
    return _back(request, form, "/tarefas", msg=message)


def _panel_context(request: Request, task_id: str) -> dict[str, Any]:
    svc = _svc(request)
    found = svc.details(task_id)
    fm = found["fields"]
    form = TaskForm.from_task(fm, found["description"])
    cfg = svc.runtime.config
    places = place_choices(request.app.state.db, cfg.folder("areas"), cfg.folder("projetos"))
    if fm.get("status") == "aguardando":  # its reminder is the follow-up
        due = found["task"]["due_at"] or ""
        form = replace(form, data=due[:10], hora=clock_text(fm.get("lembrar")))
    known = {value for _, options in places for value, _ in options}
    if form.onde and form.onde not in known:
        current = (form.onde, where_label(found["task"], cfg))
        places.insert(0, ("Atual", [current]))
    today = _today(request)
    return {
        **found,
        "t": found["task"],
        "replannable": found["can_replan"],
        "late_plan": next(iter(board.late_plans(found["task"], today)), None),
        "fm": fm,
        "form": form,
        "places": places,
        "where": where_label(found["task"], cfg),
        "days": day_choices(today),
        "active_plans": [
            {**plan, "date": dt.date.fromisoformat(plan["day"])}
            for plan in board.planned(found["task"])
        ],
        "history": list(reversed(found["history"])),
        "repeat_kinds": REPEAT_KINDS,
        "weekdays": WEEKDAYS,
        "weekday_names": WEEKDAY_NAMES,
        "interval_units": INTERVAL_UNITS,
        "nag_choices": with_current(NAG_CHOICES, form.insistir),
        "tasks_today": today,
        "tz_name": str(svc.runtime.tz),
    }


@router.get("/t/{task_id}", response_class=HTMLResponse)
def task_page(request: Request, task_id: str):
    page_user(request)
    try:
        ctx = _panel_context(request, task_id)
    except WRITE_ERRORS as exc:
        return render(request, "erro.html", status_code=404, message=failure(exc))
    if ctx["t"]["form"]:  # check-in routine: open the form instead
        return RedirectResponse(f"/checkin?t={ctx['t']['form']}", status_code=303)
    return _page(request, "tarefa.html", **ctx)


@router.get("/t/{task_id}/painel", response_class=HTMLResponse)
def task_panel(request: Request, task_id: str):
    """The task's details alone, for the sheet that opens over a list."""
    page_user(request)
    try:
        ctx = _panel_context(request, task_id)
    except WRITE_ERRORS as exc:
        return HTMLResponse(escape(capital(failure(exc))), status_code=404, headers=NO_STORE)
    return templates.TemplateResponse(request, "_tarefa_painel.html", ctx, headers=NO_STORE)


@router.get("/t/{task_id}/editar")
def edit_task_page(request: Request, task_id: str):
    page_user(request)
    return RedirectResponse(f"/t/{quote(task_id, safe='')}", status_code=303)


def _edit_section(svc: TaskService, task_id: str, action: str, form):
    """One section of the details. Only what differs from the note is written."""
    found = svc.details(task_id)
    fm, description = found["fields"], found["description"]
    was = TaskForm.from_task(fm, description)

    def text(name: str, default: str = "") -> str:
        value = form.get(name)
        return default if value is None else str(value).strip()

    if action == "lembrete" and fm.get("status") == "aguardando":
        return _move_follow_up(svc, task_id, found, text("data"), text("hora"))
    if action == "titulo":
        title = " ".join(text("titulo").split())  # it wraps on screen, it is one line in the note
        now = replace(was, titulo=title if title != " ".join(was.titulo.split()) else was.titulo)
    elif action == "onde":
        now = replace(was, onde=text("onde"))
    elif action == "descricao":
        now = replace(was, descricao=str(form.get("descricao") or ""))
    elif action == "lembrete":
        now = replace(was, data=text("data"), hora=text("hora"))
    elif action == "insistencia":
        now = replace(
            was,
            insistir=text("insistir", was.insistir),
            insistir_max=text("insistir_max", was.insistir_max),
        )
    else:  # repeticao
        now = replace(
            was,
            repeticao=text("repeticao", was.repeticao),
            dias=[str(day) for day in form.getlist("dias")],
            dia_mes=text("dia_mes"),
            ultimo_dia=text("ultimo_dia", was.ultimo_dia),
            intervalo_n=text("intervalo_n", was.intervalo_n),
            intervalo_unidade=text("intervalo_unidade", was.intervalo_unidade),
            rrule=text("rrule"),
        )
        if now.repeticao == "mensal_dia" and not now.dia_mes:
            first = str(fm.get("quando") or "")
            if len(first) >= 10 and first[8:10].isdigit():
                now.dia_mes = str(int(first[8:10]))
    fields, new_description = now.changes(fm, description)
    return svc.update(task_id, fields, new_description, actor="app")


def _move_follow_up(svc: TaskService, task_id: str, found: dict, day: str, hour: str):
    """The reminder of a waiting task is when to follow up."""
    if not day:
        raise TaskError("informe o dia da cobrança; para não cobrar mais, retome a tarefa")
    had_hour = clock_text(found["fields"].get("lembrar"))
    if day != (found["task"]["due_at"] or "")[:10]:
        result = svc.snooze(task_id, f"{day} {hour}".strip(), actor="app")
        if hour or not had_hour:
            return result
    fields = {"lembrar": hour or None} if hour != had_hour else {}
    return svc.update(task_id, fields, actor="app")


def _act(svc: TaskService, task_id: str, action: str, form):
    def value(name: str) -> str:
        return str(form.get(name) or "").strip()

    token = value("ocorrencia") or None
    day = value("dia")
    if day == "outro":
        day = value("outro_dia")
        if not day:
            raise TaskError("escolha uma data")
    known = {"actor": "app"}
    if action == "complete":
        if not token:
            raise TaskError("atualize a página antes de concluir")
        return svc.complete(task_id, value("note") or None, token=token, **known)
    if action == "undo":
        return svc.undo_completion(task_id, token=token, version=value("versao") or None, **known)
    if action == "plan":
        return svc.plan(task_id, [day], **known)
    if action == "move":
        return svc.move_plan(
            task_id,
            value("plano"),
            day,
            value("motivo"),
            from_day=value("dia_origem") or None,
            **known,
        )
    if action == "replan":
        return svc.replan(
            task_id,
            day,
            value("motivo"),
            plan=value("plano") or None,
            from_day=value("dia_origem") or None,
            **known,
        )
    if action == "cancel_plan":
        return svc.cancel_plan(task_id, value("plano"), value("motivo"), **known)
    if action == "cancel":
        return svc.cancel(task_id, value("motivo"), **known)
    if action == "waiting":
        follow_up = value("follow_up") or None
        return svc.mark_waiting(task_id, follow_up, value("note") or None, **known)
    if action in ("resume", "still_waiting", "snooze1h", "tomorrow"):
        return svc.apply_action(task_id, action, **known)
    if action == "snooze_to":
        when = f"{value('until_date')} {value('until_time')}".strip()
        return svc.snooze(task_id, when, **known)
    if action == "categoria":
        return svc.update(task_id, {"categoria": value("categoria") or "geral"}, **known)
    if action == "prazo":
        return svc.update(task_id, {"prazo": day or None}, **known)
    if action in ("titulo", "onde", "descricao", "lembrete", "repeticao", "insistencia"):
        return _edit_section(svc, task_id, action, form)
    raise TaskError("ação desconhecida")


@router.post("/t/{task_id}/acao")
async def task_action(request: Request, task_id: str):
    """Every action of the task screens."""
    page_user(request)
    form = await request.form()
    action = str(form.get("action") or "")
    svc = _svc(request)

    def work() -> dict[str, Any]:
        result = _act(svc, task_id, action, form)
        out: dict[str, Any] = {"ok": True, "message": MESSAGES.get(action, "Salvo")}
        if result.message == "sem alterações":
            out["message"] = "Esse dia já estava planejado" if action == "plan" else "Nada mudou"
        elif action == "complete" and svc.can_undo(task_id):
            row = svc.rows("t.path = ?", (result.path,))
            if row:
                out["undo"] = {
                    "url": f"/t/{quote(task_id, safe='')}/acao",
                    "ocorrencia": row_token(row[0]),
                    "versao": result.version,
                }
        return out

    fallback = f"/t/{quote(task_id, safe='')}"
    try:
        out = await run_in_threadpool(work)  # storage may be remote: never on the event loop
    except WRITE_ERRORS as exc:
        return _refused(request, form, fallback, exc)
    if request.headers.get(FROM_SCRIPT):
        return JSONResponse(out)
    return _back(request, form, fallback, msg=out["message"])


# ---- JSON API (service worker) ----------------------------------------------


class ActionIn(BaseModel):
    action: str
    occurrence: str | None = None


@router.post("/api/tasks/{task_id}/action")
def api_task_action(request: Request, task_id: str, body: ActionIn):
    api_user(request)
    if not body.occurrence:  # a push from before occurrences were named: it opens the task
        error = "este aviso é antigo; abra a tarefa para agir"
        return JSONResponse({"ok": False, "error": error}, status_code=400)
    try:
        result = _svc(request).apply_action(
            task_id, body.action, occurrence=body.occurrence, actor="app"
        )
    except WRITE_ERRORS as exc:
        return JSONResponse({"ok": False, "error": failure(exc)}, status_code=400)
    _record_notification_action(request, task_id, body.action, body.occurrence)
    return {"ok": True, "task": result.task_id, "message": NOTIFICATION_MESSAGES.get(body.action)}


class SubscriptionIn(BaseModel):
    endpoint: str
    keys: dict[str, str]
    device: str | None = None


@router.get("/api/push/key")
def push_key(request: Request):
    api_user(request)
    return {"key": request.app.state.services.push.public_key or None}


@router.post("/api/push/subscribe")
def push_subscribe(request: Request, body: SubscriptionIn):
    api_user(request)
    if "p256dh" not in body.keys or "auth" not in body.keys:
        return JSONResponse({"ok": False, "error": "assinatura incompleta"}, status_code=400)
    request.app.state.services.push.subscribe(
        body.endpoint, body.keys["p256dh"], body.keys["auth"], body.device
    )
    return {"ok": True}


class EndpointIn(BaseModel):
    endpoint: str


@router.post("/api/push/unsubscribe")
def push_unsubscribe(request: Request, body: EndpointIn):
    api_user(request)
    request.app.state.services.push.unsubscribe(body.endpoint)
    return {"ok": True}


@router.post("/api/push/test")
def push_test(request: Request):
    api_user(request)
    result = request.app.state.services.push.send(
        {
            "title": "Notificação de teste",
            "body": "Se você está vendo isto, o push funciona. 🎉",
            "tag": "teste",
            "renotify": True,
            "url": "/configuracoes",
            "actions": [],
        }
    )
    ok = result == "ok"
    messages: dict[str, Any] = {
        "ok": "Enviada.",
        "sem_aparelho": "Nenhum aparelho com notificações ativadas.",
    }
    return JSONResponse(
        {"ok": ok, "message": messages.get(result, result)}, status_code=200 if ok else 400
    )
