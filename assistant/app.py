"""Application factory: wires storage, index, vault, services, routes and jobs."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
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
from .runtime import Runtime
from .storage.base import Storage
from .vault.service import Vault
from .web.routes import router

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
        self.vault = Vault(self.storage, self.db, self.indexer, self.runtime)
        self.checkins = CheckinService(self.vault)

    def sync_once(self) -> int:
        try:
            n = self.indexer.sync()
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


async def _sync_loop(services: Services) -> None:
    while True:
        interval = int(services.runtime.config.data["sincronizacao"]["intervalo_segundos"])
        await asyncio.sleep(max(5, interval))
        await asyncio.to_thread(services.sync_once)


def create_app(settings: Settings | None = None, *, background_sync: bool = True) -> FastAPI:
    settings = settings or get_settings()
    services = Services(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await asyncio.to_thread(services.sync_once)
        task = asyncio.create_task(_sync_loop(services)) if background_sync else None
        yield
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="assistant", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.services = services
    app.state.db = services.db
    app.state.checkins = services.checkins

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        return RedirectResponse("/login", status_code=303)

    static_dir = Path(__file__).parent / "web" / "static"
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
    app.include_router(router)
    return app
