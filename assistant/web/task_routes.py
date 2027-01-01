"""Task screens, task actions, push subscription and PWA files."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from fastapi import APIRouter, Form, Request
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
from ..tasks.history import minutes_text
from ..tasks.model import RECURRING
from ..tasks.planning import CATEGORIES, parse_day
from ..tasks.service import TaskError, TaskService, text_fingerprint
from ..tasks.transitions import row_token
from ..tasks.week import next_week_day
from ..vault.frontmatter import normalize_newlines
from .assets import STATIC, static_version
from .formatting import short_date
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
    day_kind,
    deadline_badge,
    deadline_heading,
    plan_day_name,
    plans_badges,
    progress_badge,
    readable_history,
    reminder_label,
    waiting_badge,
    waiting_heading,
    week_day_name,
    where_color,
    where_label,
    work_day_choices,
    worked_badge,
)

router = APIRouter()
OTHER_VIEWS = {
    "aguardando": ("Aguardando", "waiting"),
    "recorrentes": ("Recorrentes", "recurring"),
    "feitas": ("Feitas", "done"),
}
WEEK_COOKIE = "semana"
WEEK_LAYOUTS = ("colunas", "grade")  # the first is the default
NOTIFICATION_MESSAGES = {
    "done": "Concluída",
    "resolved": "Resolvida",
    "snooze1h": "Adiada 1 hora",
    "still_waiting": "Ainda esperando",
    "resume": "Retomada para hoje",
}
MESSAGES = {
    "complete": "Concluída",
    "undo": "Conclusão desfeita",
    "plan": "Dia planejado",
    "move": "Planejamento movido",
    "replan": "Replanejada",
    "cancel_plan": "Planejamento cancelado",
    "undo_plan": "Mudança desfeita",
    "cancel": "Tarefa cancelada",
    "resume": "Tarefa retomada",
    "waiting": "Marcada como aguardando",
    "still_waiting": "Ainda esperando: nova cobrança marcada",
    "end_day": "Encerrada por hoje",
    "undo_day": "Encerramento desfeito",
    "work_log": "Registro salvo",
    "add_item": "Subtarefa adicionada",
    "check_item": "Checklist salva",
    "edit_item": "Subtarefa salva",
    "remove_item": "Subtarefa excluída",
    "waiting_for": "Espera salva",
    "snooze1h": "Lembrete adiado 1 hora",
    "tomorrow": "Lembrete adiado para amanhã",
    "snooze_to": "Lembrete adiado",
    "categoria": "Categoria salva",
    "prazo": "Prazo salvo",
    "titulo": "Título salvo",
    "onde": "Projeto ou área salvo",
    "descricao": "Notas salvas",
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
    progress_badge=progress_badge,
    waiting_badge=waiting_badge,
    waiting_heading=waiting_heading,
    week_day_name=week_day_name,
    day_kind=day_kind,
    worked_badge=worked_badge,
    minutes_text=minutes_text,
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


def week_layout(request: Request) -> str:
    kept = request.cookies.get(WEEK_COOKIE, "")
    return kept if kept in WEEK_LAYOUTS else WEEK_LAYOUTS[0]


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


@router.get("/tarefas/amanha", response_class=HTMLResponse)
def tomorrow_page(request: Request):
    page_user(request)
    svc = _svc(request)
    shown = svc.tomorrow_board()
    return _page(
        request,
        "tarefas_amanha.html",
        tab="amanha",
        board=shown,
        holiday=svc.runtime.holidays.dates.get(shown.day),
        tasks_today=_today(request),
        tz_name=str(svc.runtime.tz),
    )


@router.get("/tarefas/semana", response_class=HTMLResponse)
def week_page(request: Request, f: str | None = None):
    page_user(request)
    svc = _svc(request)
    today = _today(request)
    return _page(
        request,
        "tarefas_semana.html",
        tab="semana",
        week=svc.week_board(),
        layout=week_layout(request),
        view="planejar" if f == "planejar" else "dias",  # a phone shows one at a time
        tasks_today=today,
        tz_name=str(svc.runtime.tz),
    )


@router.post("/tarefas/semana/vista")
def set_week_layout(request: Request, vista: str = Form("")):
    """Each device keeps its own. Where there is no room for a grid it is always columns."""
    page_user(request)
    response = RedirectResponse("/tarefas/semana", status_code=303)
    if vista in WEEK_LAYOUTS:
        response.set_cookie(
            WEEK_COOKIE,
            vista,
            max_age=365 * 24 * 3600,
            httponly=True,
            samesite="lax",
            secure=request.app.state.settings.base_url.startswith("https://"),
        )
    return response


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
    waiting = f == "aguardando"
    return _page(
        request,
        "tarefas_outras.html",
        tab="outras",
        views=OTHER_VIEWS,
        current=f,
        groups=svc.waiting_board() if waiting else [],
        found=[] if waiting else svc.list(OTHER_VIEWS[f][1]),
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


def _near(day: str, today: dt.date) -> str:
    """'hoje', 'amanhã' or 'sex 08/01'."""
    date = dt.date.fromisoformat(day)
    return {0: "hoje", 1: "amanhã"}.get((date - today).days) or short_date(date)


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
    """A title is enough: category Geral, no reminder, planned for today. `dia` is another
    day, or 'sem' for none."""
    page_user(request)
    form = await request.form()
    svc = _svc(request)

    today = svc.now().date()
    wanted = str(form.get("dia") or today.isoformat())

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
        if form.get("sem_dia") or wanted == "sem":
            planned, message = [], "Tarefa criada sem dia"
        elif raw_day:
            try:
                day = parse_day(raw_day, "dia do planejamento")
            except ValueError as exc:
                raise TaskError(str(exc)) from None
            planned, message = [day], f"Tarefa criada para {_near(day.isoformat(), today)}"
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
        "next_week": next_week_day(today, svc.runtime.holidays).isoformat(),
        "ending": work_day_choices(found["task"], today),
        "worked_days": [
            {**day, "date": dt.date.fromisoformat(day["day"])}
            for day in reversed(found["worked_days"])
        ],
        "worked_today": board.worked_on(found["task"], today),
        "referer": request.headers.get("referer") or "",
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


def _short_form(
    request: Request,
    task_id: str,
    template: str,
    status: str,
    refusal: str,
    alone: bool,
    plan: str | None = None,
):
    """What an icon of a row opens: one form, in the sheet or, without script, on its own page."""
    page_user(request)
    try:
        ctx = _panel_context(request, task_id)
        if ctx["t"]["status"] != status or ctx["t"]["form"]:
            raise TaskError(refusal)
        if template == "_tarefa_encerrar.html" and ctx["t"]["mode"] == RECURRING:
            raise TaskError("tarefas recorrentes continuam sendo agendadas pelo campo 'quando'")
        ctx.update(_moving(ctx, plan))
    except WRITE_ERRORS as exc:
        if alone:
            return render(request, "erro.html", status_code=404, message=failure(exc))
        return HTMLResponse(escape(capital(failure(exc))), status_code=404, headers=NO_STORE)
    if alone:
        return _page(request, "tarefa.html", part=template, **ctx)
    return templates.TemplateResponse(request, template, ctx, headers=NO_STORE)


def _moving(ctx: dict[str, Any], ref: str | None) -> dict[str, Any]:
    """What the calendar icon is about: one planned day, the late ones, or none yet."""
    plans = ctx["active_plans"]
    plan = next((p for p in plans if ref and ref in (p["id"], p["day"])), None)
    if ref and plan is None:
        raise TaskError("esse planejamento mudou; atualize e tente de novo")
    action = "move"
    if plan is None and ctx["can_replan"]:
        plan = ctx["late_plan"]
        action = "replan"
    elif plan is None:
        plan = plans[0] if plans else None
        action = "move" if plan else "plan"
    path = urlsplit(ctx["referer"]).path
    back = path if path in ("/tarefas", "/tarefas/amanha", "/tarefas/semana") else "/tarefas/semana"
    return {"moving": plan, "plan_action": action, "back": back}


PLAN_DAY = ("_tarefa_dia.html", "aberta", "só uma tarefa aberta pode ser planejada")
END_DAY = ("_tarefa_encerrar.html", "aberta", "só uma tarefa aberta pode ser encerrada por hoje")
FOLLOW_UP = ("_tarefa_verificar.html", "aguardando", "a tarefa não está aguardando")


@router.get("/t/{task_id}/encerrar", response_class=HTMLResponse)
def end_day_page(request: Request, task_id: str):
    return _short_form(request, task_id, *END_DAY, alone=True)


@router.get("/t/{task_id}/encerrar/painel", response_class=HTMLResponse)
def end_day_panel(request: Request, task_id: str):
    return _short_form(request, task_id, *END_DAY, alone=False)


@router.get("/t/{task_id}/dias", response_class=HTMLResponse)
@router.get("/t/{task_id}/dia/{plan}", response_class=HTMLResponse)
def plan_day_page(request: Request, task_id: str, plan: str | None = None):
    """Where the calendar icon leads. `plan` is the day it was shown in."""
    return _short_form(request, task_id, *PLAN_DAY, alone=True, plan=plan)


@router.get("/t/{task_id}/dias/painel", response_class=HTMLResponse)
@router.get("/t/{task_id}/dia/{plan}/painel", response_class=HTMLResponse)
def plan_day_panel(request: Request, task_id: str, plan: str | None = None):
    return _short_form(request, task_id, *PLAN_DAY, alone=False, plan=plan)


@router.get("/t/{task_id}/verificar", response_class=HTMLResponse)
def follow_up_page(request: Request, task_id: str):
    return _short_form(request, task_id, *FOLLOW_UP, alone=True)


@router.get("/t/{task_id}/verificar/painel", response_class=HTMLResponse)
def follow_up_panel(request: Request, task_id: str):
    return _short_form(request, task_id, *FOLLOW_UP, alone=False)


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
    seen = text("visto") or None
    return svc.update(task_id, fields, new_description, actor="app", seen_description=seen)


def _move_follow_up(svc: TaskService, task_id: str, found: dict, day: str, hour: str):
    """The reminder of a waiting task is when to follow up."""
    if not day:
        return svc.mark_waiting(task_id, follow_up_on="não", actor="app")
    had_hour = clock_text(found["fields"].get("lembrar"))
    if day != (found["task"]["due_at"] or "")[:10]:
        result = svc.snooze(task_id, f"{day} {hour}".strip(), actor="app")
        if hour or not had_hour:
            return result
    fields = {"lembrar": hour or None} if hour != had_hour else {}
    return svc.update(task_id, fields, actor="app")


def _minutes(hours: str, minutes: str) -> int | None:
    """From two optional fields. None: nothing was typed."""
    if not hours and not minutes:
        return None
    if not all(part.isdecimal() and len(part) < 6 for part in (hours or "0", minutes or "0")):
        raise TaskError("informe o tempo em horas e minutos, com números inteiros")
    return int(hours or 0) * 60 + int(minutes or 0)


def _end_day(svc: TaskService, task_id: str, form, value):
    worked = value("trabalhou")
    seen_plans = value("versao_planos")
    if not seen_plans:
        raise TaskError("atualize a tarefa antes de encerrar o dia")
    days = [] if value("sem_dias") else [str(day) for day in form.getlist("dias") if day]
    if value("outro_dia") and not value("sem_dias"):
        days.append(value("outro_dia"))
    # Empty fields are an answer: what an undo had kept was shown in them, and was cleared.
    timed = "horas" in form or "minutos" in form
    # "Hoje" is only a day to go on when the day worked was another: otherwise it is hidden.
    days = [day for day in days if day != (worked or svc.now().date().isoformat())]
    return svc.end_day(
        task_id,
        days,
        minutes=(_minutes(value("horas"), value("minutos")) or 0) if timed else None,
        note=value("nota") if "nota" in form else None,
        worked_on=worked or None,
        plan=value(f"plano_{worked}") or value("plano") or None,
        seen_plans=seen_plans,
        actor="app",
    )


def _act_on_checklist(svc: TaskService, task_id: str, action: str, value):
    def number(name: str) -> int | None:
        return int(value(name)) if value(name).isdecimal() else None

    version = value("visto_checklist")
    if not version and (action != "add_item" or number("posicao") is not None):
        raise TaskError("atualize a checklist e tente de novo")
    if action == "add_item":
        return svc.add_subtasks(
            task_id,
            [value("texto")],
            position=number("posicao"),
            done=value("feito") == "1",
            seen_checklist=version or None,
            actor="app",
        )
    seen = {"number": number("numero"), "actor": "app", "seen_checklist": version}
    if action == "remove_item":
        return svc.remove_subtask(task_id, value("texto"), **seen)
    if action == "check_item":
        return svc.update_subtask(task_id, value("texto"), done=value("feito") == "1", **seen)
    return svc.update_subtask(task_id, value("texto"), text=value("novo"), **seen)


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
    if action == "undo_plan":
        return svc.undo_planning(task_id, value("desfazer"), **known)
    if action == "end_day":
        return _end_day(svc, task_id, form, value)
    if action == "undo_day":
        return svc.undo_day(task_id, value("plano") or None, **known)
    if action == "work_log":
        spent = _minutes(value("horas"), value("minutos")) or 0
        return svc.update_work(task_id, value("plano"), spent, value("nota"), **known)
    if action in ("add_item", "check_item", "edit_item", "remove_item"):
        return _act_on_checklist(svc, task_id, action, value)
    if action == "waiting":
        return svc.mark_waiting(
            task_id,
            waiting_for=value("por"),
            follow_up_on=day or None,
            worked_today=value("trabalhei") == "1",
            **known,
        )
    if action == "waiting_for":
        return svc.mark_waiting(task_id, waiting_for=value("por"), **known)
    if action == "resume":
        return svc.resume(task_id, days=[day] if day else [], **known)
    if action == "still_waiting":
        return svc.still_waiting(task_id, day or None, **known)
    if action in ("snooze1h", "tomorrow"):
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
        if result.checklist_version is not None:
            out["visto_checklist"] = result.checklist_version
        if result.message == "sem alterações":
            out["message"] = "Esse dia já estava planejado" if action == "plan" else "Nada mudou"
        elif action in ("plan", "move", "replan", "cancel_plan"):
            day = str(form.get("dia") or "")
            day = str(form.get("outro_dia") or "") if day == "outro" else day
            if action != "cancel_plan":
                verb = "Planejada" if action == "plan" else "Movida"
                out["message"] = f"{verb} para {_near(day, svc.now().date())}"
            if result.undo:
                out["undo"] = {"url": here, "action": "undo_plan", "desfazer": result.undo}
        elif action == "undo":
            if svc.resolve(task_id)["status"] == "aguardando":
                out["message"] = "Conclusão desfeita: voltou a aguardar"
        elif action == "end_day" and (plan := svc.undoable_day(task_id)):
            out["undo"] = {"url": here, "action": "undo_day", "plano": plan}
        elif action == "remove_item":
            out["undo"] = {
                "url": here,
                "action": "add_item",
                "texto": str(form.get("texto") or ""),
                "posicao": str(form.get("numero") or ""),
                "feito": str(form.get("feito") or ""),
                "visto_checklist": result.checklist_version,
            }
        elif action == "complete" and svc.can_undo(task_id):
            row = svc.rows("t.path = ?", (result.path,))
            if row:
                out["undo"] = {
                    "url": here,
                    "action": "undo",
                    "ocorrencia": row_token(row[0]),
                    "versao": result.version,
                }
        if action == "descricao":  # what the next save is typed over
            notes = normalize_newlines(str(form.get("descricao") or "")).strip()
            out["visto"] = text_fingerprint(notes)
        return out

    here = f"/t/{quote(task_id, safe='')}/acao"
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
