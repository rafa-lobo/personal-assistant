"""Pages (Portuguese UI) and JSON API."""

from __future__ import annotations

import datetime as dt
import json
import secrets
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from ..auth.microsoft import safe_next
from ..auth.sessions import (
    COOKIE_NAME,
    DEV_USER,
    LoginRequired,
    create_session,
    current_user,
    delete_session,
    set_session_cookie,
    upsert_user,
)
from ..checkin import stats as habit_stats
from ..checkin.daily import COMPLETE
from ..checkin.form import AnswerError
from ..checkin.service import CheckinError
from ..checkin.stats import DONE, MISSED, NO_DATA
from ..storage.base import StorageError, VersionConflict
from ..tasks import board as task_board
from . import charts
from .assets import static_url
from .formatting import long_date, relative_day, short_date
from .icons import icon

# The cookie holds the choice on this device; without it the system decides.
THEMES = {"claro": "light", "escuro": "dark"}
THEME_COOKIE = "tema"


def theme_of(request: Request) -> str:
    return THEMES.get(request.cookies.get(THEME_COOKIE, ""), "")


templates = Jinja2Templates(
    directory=str(Path(__file__).parent / "templates"),
    context_processors=[lambda request: {"theme": theme_of(request)}],
)
templates.env.globals.update(
    short_date=short_date, long_date=long_date, icon=icon, static_url=static_url
)
templates.env.filters["tojson_attr"] = lambda v: json.dumps(v, ensure_ascii=False, default=str)

router = APIRouter()
# Nothing personal stays in the browser's own cache, which logout cannot clear.
NO_STORE = {"Cache-Control": "no-store"}
HABITS_ON_TODAY = 5


class SetupRequired(Exception):
    """OneDrive not connected or no vault folder chosen: redirect to /configurar."""


def page_user(request: Request) -> dict:
    user = current_user(request)
    if user is None:
        raise LoginRequired()
    if not request.app.state.services.storage_ready:
        raise SetupRequired()
    return user


def api_user(request: Request) -> dict:
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="sessão expirada, entre de novo")
    if not request.app.state.services.storage_ready:
        raise HTTPException(status_code=503, detail="OneDrive ainda não conectado")
    return user


def render(request: Request, name: str, status_code: int = 200, **ctx: Any) -> HTMLResponse:
    ctx.setdefault("nav", name.split(".")[0])
    if ctx["nav"]:
        state = request.app.state
        row = state.db.query_one("SELECT COUNT(*) AS n FROM problems")
        bank = len(state.services.finance_sync.problems())
        ctx.setdefault("problem_count", (row["n"] if row else 0) + bank)
        ctx.setdefault("today_iso", state.checkins.today().isoformat())
        ctx.setdefault("finance_on", state.services.finance.enabled)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def today_context(tasks) -> dict[str, Any]:
    """The task part of Hoje, the same on the home tab and in Tarefas."""
    active = tasks.active_rows()
    today = tasks.now().date()
    shown = tasks.today_board()
    return {
        "board": shown,
        "undoable": {
            t["path"] for t in shown.done if t["status"] == "feita" or tasks.can_undo(t["path"])
        },
        "undoable_days": {t["path"]: tasks.undoable_day(t["path"]) for t in shown.worked},
        "waiting_count": sum(1 for t in active if t["status"] == "aguardando"),
        "reminder_count": task_board.reminder_board(active, today).until_today,
        "tomorrow_count": sum(
            1 for t in active if task_board.planned_on(t, today + dt.timedelta(days=1))
        ),
        "tasks_today": today,
        "tz_name": str(tasks.runtime.tz),
    }


# ---- health and login ---------------------------------------------------


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str | None = None):
    if current_user(request):
        return RedirectResponse(safe_next(next) or "/", status_code=303)
    return login_render(request, next_url=safe_next(next))


def login_render(
    request: Request,
    error: str | None = None,
    status_code: int = 200,
    next_url: str | None = None,
):
    settings = request.app.state.settings
    return render(
        request,
        "login.html",
        status_code=status_code,
        dev_mode=settings.dev_mode,
        dev_code=bool(settings.dev_login_code),
        ms_enabled=settings.microsoft_enabled,
        error=error,
        next_url=next_url,
        nav=None,
    )


@router.post("/login/dev")
async def login_dev(request: Request):
    settings = request.app.state.settings
    if not settings.dev_mode:
        raise HTTPException(status_code=404)
    form = await request.form()
    if settings.dev_login_code:
        code = form.get("code", "")
        if not secrets.compare_digest(str(code), settings.dev_login_code):
            return login_render(request, "Código incorreto.", 403)
    db = request.app.state.db
    upsert_user(db, DEV_USER["id"], DEV_USER["email"], DEV_USER["name"])
    token = create_session(db, DEV_USER["id"], request.headers.get("user-agent"))
    response = RedirectResponse(safe_next(str(form.get("next") or "")) or "/", status_code=303)
    set_session_cookie(response, token, settings.secure_cookies)
    return response


@router.post("/logout")
def logout(request: Request):
    delete_session(request.app.state.db, request.cookies.get(COOKIE_NAME))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


# ---- pages ---------------------------------------------------------------


@router.get("/", response_class=HTMLResponse)
def today_page(request: Request):
    page_user(request)
    svc = request.app.state.checkins
    today = svc.today()
    cards = []
    schema = svc.runtime.schema
    if schema:
        for day in (today - dt.timedelta(days=1), today):
            for kind in schema.kind_names:
                complete = svc.is_complete(day, kind)
                if day < today and complete:
                    continue
                cards.append(
                    {
                        "day": day,
                        "day_label": relative_day(day, today),
                        "kind": kind,
                        "title": schema.kind(kind).title,
                        "complete": complete,
                    }
                )
    tracked = habit_stats.tracked(svc.runtime.config.habits)[:HABITS_ON_TODAY]
    data = habit_stats.load_checkins(request.app.state.db) if tracked else {}
    response = render(
        request,
        "hoje.html",
        today=today,
        cards=cards,
        **today_context(request.app.state.tasks),
        habits=[habit_stats.habit_stats(h, data, today) for h in tracked],
        states={"done": DONE, "missed": MISSED, "no_data": NO_DATA},
        saved=request.query_params.get("salvo"),
        msg=request.query_params.get("msg"),
        error=request.query_params.get("erro"),
        schema_ok=schema is not None,
        first_sync=request.app.state.services.first_sync_running,
        connection_problem=request.app.state.services.connection_problem,
    )
    response.headers.update(NO_STORE)
    return response


@router.get("/checkin", response_class=HTMLResponse)
def checkin_page(request: Request, d: str | None = None, t: str | None = None):
    page_user(request)
    svc = request.app.state.checkins
    try:
        day = dt.date.fromisoformat(d) if d else svc.today()
        kind = t or svc.default_kind()
        if day > svc.today():
            raise CheckinError("não é possível preencher check-in de data futura")
        state = svc.load(day, kind)
    except (ValueError, CheckinError) as exc:
        return render(request, "erro.html", message=str(exc), status_code=400)
    schema = svc.schema
    fields_json = [
        {
            "name": f.name,
            "type": f.type,
            "condition": f.condition,
            "skippable": f.skippable,
            "question": f.question,
            "restQuestion": f.rest_question,
            "dropRange": list(f.drop_range),
        }
        for f in state.fields
    ]
    config = {
        "date": day.isoformat(),
        "kind": kind,
        "fields": fields_json,
        "answers": state.answers,
        "dayMode": state.day_mode,
        "modeKey": schema.mode_key,
    }
    other_kinds = [k for k in schema.kind_names if k != kind]
    response = render(
        request,
        "checkin.html",
        state=state,
        schema=schema,
        config=config,
        relative=relative_day(day, svc.today()),
        prev_day=(day - dt.timedelta(days=1)).isoformat(),
        next_day=(day + dt.timedelta(days=1)).isoformat() if day < svc.today() else None,
        other_kinds=[(k, schema.kind(k).title) for k in other_kinds],
    )
    response.headers.update(NO_STORE)
    return response


@router.get("/habitos", response_class=HTMLResponse)
def habits_page(request: Request):
    page_user(request)
    app = request.app
    svc = app.state.checkins
    runtime = svc.runtime
    today = svc.today()
    data = habit_stats.load_checkins(app.state.db)
    schema = runtime.schema
    field_kind = (
        {f.name: k for k in schema.kind_names for f in schema.kind(k).fields} if schema else {}
    )
    habits = []
    for h in habit_stats.tracked(runtime.config.habits):
        st = habit_stats.habit_stats(h, data, today)
        grid = charts.habit_grid(st, today, field_kind.get(h["campo"]))
        habits.append({"stats": st, "grid": grid})
    scales = []
    for name in runtime.config.scales:
        label = name
        if schema:
            for k in schema.kinds.values():
                for f in k.fields:
                    if f.name == name:
                        label = f.question.rstrip("?")
        series = habit_stats.scale_series(name, label, data, today)
        scales.append({"series": series, "svg": charts.scale_line(series)})
    kinds = schema.kind_names if schema else []
    adh = habit_stats.adherence(data, kinds, today)
    return render(
        request,
        "habitos.html",
        habits=habits,
        scales=scales,
        adherence=adh,
        kind_titles={k: schema.kind(k).title for k in kinds} if schema else {},
        states={"done": DONE, "missed": MISSED, "no_data": NO_DATA},
    )


@router.get("/atencao", response_class=HTMLResponse)
def attention_page(request: Request):
    page_user(request)
    db = request.app.state.db
    problems = db.query("SELECT path, kind, message, detected_at FROM problems ORDER BY kind, path")
    sync = db.query_one("SELECT last_sync, last_error FROM sync_state WHERE id = 1")
    bank = request.app.state.services.finance_sync.problems()
    return render(request, "atencao.html", problems=problems, sync=sync, bank_problems=bank)


@router.get("/configuracoes", response_class=HTMLResponse)
def settings_page(request: Request):
    user = page_user(request)
    services = request.app.state.services
    devices = services.db.query(
        "SELECT endpoint, device, created_at FROM push_subscriptions ORDER BY created_at"
    )
    location = services.storage.location() if services.remote else None
    return render(
        request,
        "configuracoes.html",
        user=user,
        push_enabled=services.push.enabled,
        devices=devices,
        remote=services.remote,
        location=location,
        owner=services.auth.owner_email() if services.auth else None,
        vault_from_env=bool(services.settings.onedrive_vault_path),
        connections=request.app.state.mcp.oauth.connections(),
        mcp_url=services.settings.base_url.rstrip("/") + "/mcp",
        msg=request.query_params.get("msg"),
        erro=request.query_params.get("erro"),
    )


@router.post("/configuracoes/tema")
def set_theme(request: Request, tema: str = Form("")):
    page_user(request)
    response = RedirectResponse("/configuracoes#aparencia", status_code=303)
    if tema in THEMES:
        response.set_cookie(
            THEME_COOKIE,
            tema,
            max_age=365 * 24 * 3600,
            httponly=True,
            samesite="lax",
            secure=request.app.state.settings.base_url.startswith("https://"),
        )
    else:
        response.delete_cookie(THEME_COOKIE)
    return response


# ---- API -----------------------------------------------------------------


class CheckinIn(BaseModel):
    date: dt.date
    kind: str
    answers: dict[str, Any]


@router.post("/api/checkin")
def api_checkin(request: Request, body: CheckinIn):
    api_user(request)
    svc = request.app.state.checkins
    try:
        path = svc.submit(body.date, body.kind, body.answers, actor="app")
    except AnswerError as exc:
        return JSONResponse({"ok": False, "errors": exc.errors}, status_code=422)
    except CheckinError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except VersionConflict:
        return JSONResponse(
            {"ok": False, "error": "o arquivo do dia mudou enquanto salvava; tente de novo"},
            status_code=409,
        )
    except StorageError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    return {"ok": True, "path": path, "status": COMPLETE}
