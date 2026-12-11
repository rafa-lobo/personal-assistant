"""Application factory: wires storage, index, vault, services, routes and jobs."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from .auth.sessions import LoginRequired
from .checkin.service import CheckinService
from .config import Settings, get_settings
from .db import Database
from .index.indexer import Indexer
from .reminders.engine import ReminderEngine
from .reminders.push import PushSender
from .runtime import Runtime
from .storage.base import Storage
from .tasks.indexing import make_task_handler
from .tasks.service import TaskService
from .vault.service import Vault
from .web.routes import router
from .web.task_routes import router as task_router

log = logging.getLogger(__name__)


def build_storage(settings: Settings) -> Storage:
    if settings.storage == "local":
        from .storage.local import LocalStorage

        return LocalStorage(settings.local_vault_path)
    raise NotImplementedError("STORAGE=onedrive ainda não implementado")


class Services:
    """Everything the app needs, built once. Also used by the CLI."""

    def __init__(self, settings: Settings, environ: dict[str, str] | None = None):
        self.settings = settings
        self.db = Database(settings.db_path)
        self.db.migrate()
        self.storage = build_storage(settings)
        self.runtime = Runtime(self.storage, environ)
        self.runtime.reload()
        self.indexer = Indexer(self.db, self.storage, self.runtime)
        handler, remove = make_task_handler(self.runtime)
        self.indexer.type_handlers["tarefa"] = handler
        self.indexer.remove_hooks.append(remove)
        self.vault = Vault(self.storage, self.db, self.indexer, self.runtime)
        self.checkins = CheckinService(self.vault)
        self.tasks = TaskService(self.vault)
        self.push = PushSender(
            self.db, settings.vapid_public_key, settings.vapid_private_key, settings.vapid_subject
        )
        self.reminders = ReminderEngine(self.db, self.runtime, self.push, self.checkins)
        self._last_sync: float = 0.0

    def sync_once(self) -> int:
        try:
            n = self.indexer.sync()
            self.tasks.ensure_ids()
            error = None
        except Exception as exc:  # keep the loop alive; show the error on Atenção
            log.exception("sync failed")
            n, error = 0, f"{type(exc).__name__}: {exc}"
        now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.db.execute(
            "INSERT INTO sync_state (id, last_sync, last_error) VALUES (1, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET last_sync = excluded.last_sync,"
            " last_error = excluded.last_error",
            (now, error),
        )
        return n

    def sync_if_due(self) -> None:
        """Called every few seconds; syncs at the vault's configured interval."""
        interval = int(self.runtime.config.data["sincronizacao"]["intervalo_segundos"])
        if time.monotonic() - self._last_sync >= max(5, interval):
            self._last_sync = time.monotonic()
            self.sync_once()

    def run_reminders(self) -> None:
        try:
            self.reminders.run()
        except Exception:
            log.exception("reminder run failed")


def start_scheduler(services: Services):
    """In-process jobs. The service must run as a single replica."""
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    scheduler = BackgroundScheduler(timezone="UTC")
    opts = {"max_instances": 1, "coalesce": True, "misfire_grace_time": 30}
    scheduler.add_job(services.sync_if_due, "interval", seconds=5, id="sync", **opts)
    scheduler.add_job(services.run_reminders, CronTrigger(second=2), id="reminders", **opts)
    scheduler.start()
    return scheduler


def create_app(settings: Settings | None = None, *, background_jobs: bool = True) -> FastAPI:
    settings = settings or get_settings()
    services = Services(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await asyncio.to_thread(services.sync_once)
        scheduler = start_scheduler(services) if background_jobs else None
        yield
        if scheduler:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="assistant", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.services = services
    app.state.db = services.db
    app.state.checkins = services.checkins
    app.state.tasks = services.tasks

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        return RedirectResponse("/login", status_code=303)

    static_dir = Path(__file__).parent / "web" / "static"
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
    app.include_router(router)
    app.include_router(task_router)
    return app
