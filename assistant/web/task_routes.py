"""Task screens, task actions, push subscription and PWA files."""

from __future__ import annotations

import datetime as dt
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from pydantic import BaseModel

from ..storage.base import StorageError, VersionConflict
from ..tasks.document import TaskDocument
from ..tasks.service import TaskError, description_of, history_entries
from ..vault.frontmatter import to_jsonable
from .assets import STATIC, static_version
from .formatting import due_label
from .routes import api_user, page_user, render, templates
from .task_form import (
    INTERVAL_UNITS,
    NAG_CHOICES,
    REPEAT_KINDS,
    WEEKDAY_NAMES,
    WEEKDAYS,
    FormError,
    TaskForm,
    describe_repeat,
    place_choices,
    place_label,
    with_current,
)

router = APIRouter()
FILTERS = {
    "hoje": ("Hoje", ["overdue", "today"]),
    "proximas": ("Próximas", ["upcoming"]),
    "aguardando": ("Aguardando", ["waiting"]),
    "recorrentes": ("Recorrentes", ["recurring"]),
    "feitas": ("Feitas", ["done"]),
}
ACTION_MESSAGES = {
    "done": "Concluída",
    "resolved": "Resolvida",
    "snooze1h": "Adiada 1 hora",
    "tomorrow": "Adiada para amanhã",
    "still_waiting": "Contagem reiniciada",
    "resume": "Retomada",
}

WRITE_ERRORS = (TaskError, StorageError)


def failure(exc: Exception) -> str:
    if isinstance(exc, VersionConflict):
        return "a tarefa mudou enquanto salvava; tente de novo"
    if isinstance(exc, StorageError):
        return f"não foi possível salvar; tente de novo ({exc})"
    return str(exc)


templates.env.globals.update(
    due_label=due_label, describe_repeat=describe_repeat, place_label=place_label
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


@router.get("/tarefas", response_class=HTMLResponse)
def tasks_page(request: Request, f: str = "hoje"):
    page_user(request)
    if f not in FILTERS:
        f = "hoje"
    svc = _svc(request)
    groups = []
    for key in FILTERS[f][1]:
        title = {"overdue": "Atrasadas", "today": "Hoje"}.get(key, "")
        if key in ("overdue", "today"):
            shown = svc.reminder_board()
            found = shown.past if key == "overdue" else shown.today
            groups.append((title, [t for t in found if t["status"] == "aberta"]))
        else:
            groups.append((title, svc.list(key)))
    return render(
        request,
        "tarefas.html",
        nav="tarefas",
        filters=FILTERS,
        current=f,
        groups=groups,
        today=_today(request),
        msg=request.query_params.get("msg"),
    )


def _form_context(request: Request, form: TaskForm, errors: dict | None = None, **extra):
    cfg = request.app.state.services.runtime.config
    places = place_choices(request.app.state.db, cfg.folder("areas"), cfg.folder("projetos"))
    known = {v for _, opts in places for v, _ in opts}
    if form.onde and form.onde not in known:
        places.insert(0, ("Atual", [(form.onde, form.onde.split(":", 1)[1])]))
    return {
        "form": form,
        "errors": errors or {},
        "places": places,
        "repeat_kinds": REPEAT_KINDS,
        "weekdays": WEEKDAYS,
        "weekday_names": WEEKDAY_NAMES,
        "nag_choices": with_current(NAG_CHOICES, form.insistir),
        "interval_units": INTERVAL_UNITS,
        "nav": "tarefas",
        **extra,
    }


@router.get("/tarefas/nova", response_class=HTMLResponse)
def new_task_page(request: Request):
    page_user(request)
    form = TaskForm()
    return render(request, "tarefa_form.html", **_form_context(request, form, editing=None))


@router.post("/tarefas/nova", response_class=HTMLResponse)
async def new_task_submit(request: Request):
    page_user(request)
    form = TaskForm.from_post(await request.form())
    try:
        fields = form.to_fields()
        result = _svc(request).create(
            fields["titulo"],
            actor="app",
            when=fields["quando"],
            repeat=fields["repetir"],
            interval_after_done=fields["intervalo_apos_conclusao"],
            area=fields["area"],
            project=fields["projeto"],
            description=form.descricao,
            nag_every=fields["insistir"],
            nag_max=fields["insistir_max"],
        )
    except FormError as exc:
        ctx = _form_context(request, form, exc.errors, editing=None)
        return render(request, "tarefa_form.html", status_code=422, **ctx)
    except WRITE_ERRORS as exc:
        ctx = _form_context(request, form, {"geral": failure(exc)}, editing=None)
        return render(request, "tarefa_form.html", status_code=422, **ctx)
    return RedirectResponse(f"/t/{result.task_id}?msg=Tarefa+criada", status_code=303)


def _load(request: Request, task_id: str):
    svc = _svc(request)
    row = svc.resolve(task_id)
    text, _ = svc.vault.read_text(row["path"])
    doc = TaskDocument.parse(text)
    return dict(row), to_jsonable(doc.data()), doc.body


@router.get("/t/{task_id}", response_class=HTMLResponse)
def task_page(request: Request, task_id: str):
    page_user(request)
    try:
        row, fm, body = _load(request, task_id)
    except TaskError as exc:
        return render(request, "erro.html", status_code=404, message=str(exc))
    if row["form"]:  # check-in routine: open the form instead
        return RedirectResponse(f"/checkin?t={row['form']}", status_code=303)
    return render(
        request,
        "tarefa.html",
        nav="tarefas",
        task=row,
        fm=fm,
        description=description_of(body),
        history=list(reversed(history_entries(body))),
        today=_today(request),
        msg=request.query_params.get("msg"),
        error=request.query_params.get("erro"),
        tomorrow=(_today(request) + dt.timedelta(days=1)).isoformat(),
    )


@router.get("/t/{task_id}/editar", response_class=HTMLResponse)
def edit_task_page(request: Request, task_id: str):
    page_user(request)
    try:
        row, fm, body = _load(request, task_id)
    except TaskError as exc:
        return render(request, "erro.html", status_code=404, message=str(exc))
    form = TaskForm.from_task(fm, description_of(body))
    return render(request, "tarefa_form.html", **_form_context(request, form, editing=row))


@router.post("/t/{task_id}/editar", response_class=HTMLResponse)
async def edit_task_submit(request: Request, task_id: str):
    page_user(request)
    form = TaskForm.from_post(await request.form())
    try:
        row, fm, body = _load(request, task_id)
        fields, description = form.changes(fm, description_of(body))
        _svc(request).update(task_id, fields, description=description, actor="app")
    except FormError as exc:
        ctx = _form_context(request, form, exc.errors, editing={"id": task_id})
        return render(request, "tarefa_form.html", status_code=422, **ctx)
    except WRITE_ERRORS as exc:
        ctx = _form_context(request, form, {"geral": failure(exc)}, editing={"id": task_id})
        return render(request, "tarefa_form.html", status_code=422, **ctx)
    return RedirectResponse(f"/t/{row['id'] or task_id}?msg=Tarefa+salva", status_code=303)


@router.post("/t/{task_id}/acao", response_class=HTMLResponse)
async def task_action(request: Request, task_id: str):
    """Actions from the Hoje/Tarefas lists (htmx) and the task page (plain form)."""
    page_user(request)
    form = await request.form()
    action = form.get("action", "")
    svc = _svc(request)
    is_htmx = request.headers.get("HX-Request") == "true"
    try:
        if action == "snooze_to":
            when = form.get("until_date", "")
            if form.get("until_time"):
                when = f"{when} {form['until_time']}"
            svc.snooze(task_id, when, actor="app")
            message = "Adiada"
        elif action == "waiting":
            svc.mark_waiting(
                task_id, form.get("follow_up") or None, form.get("note") or None, actor="app"
            )
            message = "Marcada como aguardando"
        elif action == "cancel":
            svc.cancel(task_id, form.get("reason", ""), actor="app")
            message = "Cancelada"
        elif action == "complete":
            svc.complete(task_id, form.get("note") or None, actor="app")
            message = "Concluída"
        else:
            svc.apply_action(task_id, action, actor="app")
            message = ACTION_MESSAGES.get(action, "Feito")
    except WRITE_ERRORS as exc:
        text = failure(exc)
        if is_htmx:
            return templates.TemplateResponse(
                request, "_task_result.html", {"task_id": task_id, "message": text, "ok": False}
            )
        return RedirectResponse(f"/t/{task_id}?erro={quote(text)}", status_code=303)
    if is_htmx:
        return templates.TemplateResponse(
            request, "_task_result.html", {"task_id": task_id, "message": message, "ok": True}
        )
    return RedirectResponse(f"/t/{task_id}?msg={quote(message)}", status_code=303)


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
    return {"ok": True, "task": result.task_id, "message": ACTION_MESSAGES.get(body.action)}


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
