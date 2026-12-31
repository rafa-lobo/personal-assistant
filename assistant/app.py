"""Application factory: wires storage, index, vault, services, routes and jobs."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from .auth.microsoft import MicrosoftAuth
from .auth.sessions import DEV_USER, LoginRequired
from .checkin.service import CheckinService
from .config import Settings, get_settings
from .db import Database
from .finance import indexing as finance_indexing
from .finance.review import FinanceReview
from .finance.service import FinanceService
from .finance.shared_export import SharedFinanceExport
from .finance.sync import FinanceSync
from .index.indexer import Indexer
from .mcp_server.server import AssistantMCP
from .reminders.engine import ReminderEngine
from .reminders.push import PushSender
from .runtime import Runtime
from .storage.base import NotConnected, Storage, StorageError
from .tasks.indexing import make_task_handler
from .tasks.service import TaskService
from .vault.paths import in_shared_export
from .vault.service import Vault
from .web.assets import VersionedStatic
from .web.auth_routes import router as auth_router
from .web.finance_routes import router as finance_router
from .web.mcp_routes import router as mcp_router
from .web.origin import SameOriginMiddleware
from .web.routes import SetupRequired, router
from .web.task_routes import router as task_router

log = logging.getLogger(__name__)


def build_auth(settings: Settings, db: Database, app_factory=None) -> MicrosoftAuth | None:
    if not settings.microsoft_enabled:
        return None
    return MicrosoftAuth(
        db,
        client_id=settings.ms_client_id,
        client_secret=settings.ms_client_secret,
        authority=settings.ms_authority,
        encryption_key=settings.encryption_key,
        redirect_uri=settings.redirect_uri,
        app_factory=app_factory,
    )


def build_storage(settings: Settings, db: Database, auth: MicrosoftAuth | None, http=None):
    if settings.storage == "local":
        from .storage.local import LocalStorage

        return LocalStorage(settings.local_vault_path)
    from .storage.graph import GraphClient
    from .storage.onedrive import OneDriveStorage

    assert auth is not None  # enforced by Settings validation
    return OneDriveStorage(db, GraphClient(auth.access_token, http=http), settings.mirror_dir)


class Services:
    """Everything the app needs, built once. Also used by the CLI.

    `graph_http`, `auth_app_factory` and `pluggy_transport` let tests replace Graph,
    msal and Pluggy.
    """

    def __init__(
        self,
        settings: Settings,
        environ: dict[str, str] | None = None,
        *,
        graph_http=None,
        auth_app_factory=None,
        pluggy_transport=None,
    ):
        self.settings = settings
        self.db = Database(settings.db_path)
        self.db.migrate()
        self.auth = build_auth(settings, self.db, auth_app_factory)
        self.storage: Storage = build_storage(settings, self.db, self.auth, graph_http)
        self.runtime = Runtime(self.storage, environ)
        self._runtime_loaded = False
        if self.remote:
            self.storage.skip_prefetch = lambda path: in_shared_export(path, self.runtime.config)
        self._sync_lock = threading.RLock()
        self.first_sync_running = False
        self.connection_problem: str | None = None
        self.after_sync: list = []  # callbacks run after each successful sync
        if self.storage_ready:
            self._load_runtime()
        self.indexer = Indexer(self.db, self.storage, self.runtime)
        handler, remove = make_task_handler(self.runtime)
        self.indexer.type_handlers["tarefa"] = handler
        self.indexer.remove_hooks.append(remove)
        self.indexer.type_handlers.update(finance_indexing.make_note_handlers(self.runtime))
        handler, remove = finance_indexing.make_data_handler(self.runtime)
        self.indexer.path_handlers.append(handler)
        self.indexer.remove_hooks.append(remove)
        self.vault = Vault(self.storage, self.db, self.indexer, self.runtime)
        self.checkins = CheckinService(self.vault)
        self.tasks = TaskService(self.vault)
        self.finance = FinanceService(self.vault)
        self.finance_review = FinanceReview(self.finance)
        self.finance_sync = FinanceSync(
            self.finance, settings, refresh=self.sync_once, transport=pluggy_transport
        )
        self.shared_finance = SharedFinanceExport(self.finance, self.finance_sync.batch_lock)
        self.push = PushSender(
            self.db, settings.vapid_public_key, settings.vapid_private_key, settings.vapid_subject
        )
        self.reminders = ReminderEngine(self.db, self.runtime, self.push, self.checkins)
        self._last_sync: float = 0.0

    # ---- storage state -------------------------------------------------------

    @property
    def remote(self) -> bool:
        return self.settings.storage == "onedrive"

    @property
    def storage_ready(self) -> bool:
        """Local storage always is; OneDrive needs a connected account and a vault folder."""
        if not self.remote:
            return True
        return self.auth is not None and self.auth.connected and self.storage.location() is not None

    # ---- access --------------------------------------------------------------

    def owner(self) -> str | None:
        """The one account that may use this deployment (it serves a single vault)."""
        if self.settings.dev_mode:
            return DEV_USER["email"]
        allowed = self.settings.allowed_user_list
        if self.remote:
            owner = self.auth.owner_email() if self.auth else None
            return owner if owner in allowed else None
        return allowed[0] if allowed else None

    def is_owner(self, email: str | None) -> bool:
        owner = self.owner()
        return bool(owner and email and email.lower() == owner)

    def revoke_other_accounts(self) -> None:
        """Remove access left by accounts that signed in when more than one could."""
        if self.settings.dev_mode:
            return
        owner = self.owner()
        if owner is None:  # nobody to compare with; access is refused on each request
            return
        with self.db.connect() as conn:
            sessions = conn.execute(
                "DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE email != ?)",
                (owner,),
            ).rowcount
            tokens = conn.execute(
                "UPDATE mcp_tokens SET revoked_at = ?"
                " WHERE revoked_at IS NULL AND LOWER(COALESCE(subject, '')) != ?",
                (dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), owner),
            ).rowcount
            if sessions:  # subscriptions don't say whose phone they are
                conn.execute("DELETE FROM push_subscriptions")
        if sessions or tokens:
            log.warning("revoked %d sessions and %d tokens of other accounts", sessions, tokens)

    def _load_runtime(self) -> None:
        try:
            self.runtime.reload()
            self._runtime_loaded = True
        except StorageError as exc:
            log.warning("could not load vault configuration: %s", type(exc).__name__)

    def ensure_vault(self) -> None:
        """Apply ONEDRIVE_VAULT_PATH when set and different from the current folder."""
        wanted = self.settings.onedrive_vault_path.strip().strip("/")
        if not (self.remote and wanted and self.auth and self.auth.connected):
            return
        loc = self.storage.location()
        if loc is not None and loc.path.lower() == wanted.lower():
            return
        drive_id = self.storage.my_drive_id()
        folder = self.storage.folder_by_path(drive_id, wanted)
        self.connect_vault(drive_id, folder.id, folder.path)

    def connect_vault(self, drive_id: str, item_id: str, path: str) -> None:
        """Use another OneDrive folder as the vault: forget the old index and mirror."""
        with self._sync_lock:
            log.info("vault folder set to %s", path)
            self.storage.configure(drive_id, item_id, path)
            self.indexer.clear()
            self.shared_finance.clear()
            self._runtime_loaded = False

    def start_background_sync(self) -> None:
        self.first_sync_running = True
        threading.Thread(target=self.sync_once, name="first-sync", daemon=True).start()

    # ---- jobs ------------------------------------------------------------------

    def sync_once(self, *, export: bool = True) -> int:
        with self._sync_lock:
            return self._sync(export=export)

    def export_shared_finances(self, month="all", *, dry_run=False, force=False):
        with self._sync_lock:
            return self.shared_finance.run(month, dry_run=dry_run, force=force)

    def _sync(self, *, export: bool = True) -> int:
        if self.remote:
            try:
                self.ensure_vault()
            except StorageError as exc:
                self._record_sync(0, f"{type(exc).__name__}: {exc}")
                return 0
        if not self.storage_ready:
            return 0
        # First download of a OneDrive vault: Hoje says so while it runs.
        self.first_sync_running = self.remote and (
            self.db.query_one("SELECT 1 FROM sync_state WHERE id = 1 AND delta_link IS NOT NULL")
            is None
        )
        try:
            if not self._runtime_loaded:
                self._load_runtime()
            n = self.indexer.sync()
            self.tasks.ensure_ids()
            if export:
                self.shared_finance.automatic()
            for callback in self.after_sync:
                callback()
            error = None
            self.connection_problem = None
        except NotConnected as exc:
            n, error = 0, str(exc)
            self.connection_problem = str(exc)
        except Exception as exc:  # keep the loop alive; show the error on Atenção
            log.exception("sync failed")
            n, error = 0, f"{type(exc).__name__}: {exc}"
        finally:
            self.first_sync_running = False
        self._record_sync(n, error)
        return n

    def _record_sync(self, n: int, error: str | None) -> None:
        now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.db.execute(
            "INSERT INTO sync_state (id, last_sync, last_error) VALUES (1, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET last_sync = excluded.last_sync,"
            " last_error = excluded.last_error",
            (now, error),
        )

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
    scheduler.add_job(services.finance_sync.run_if_due, "interval", minutes=15, id="bank", **opts)
    scheduler.add_job(services.run_reminders, CronTrigger(second=2), id="reminders", **opts)
    scheduler.start()
    return scheduler


def create_app(
    settings: Settings | None = None,
    *,
    background_jobs: bool = True,
    services: Services | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    services = services or Services(settings)
    mcp = AssistantMCP(services, settings.base_url)
    services.after_sync.append(mcp.refresh_instructions)
    mcp_app = mcp.asgi_app()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await asyncio.to_thread(services.revoke_other_accounts)
        await asyncio.to_thread(services.sync_once)
        scheduler = start_scheduler(services) if background_jobs else None
        async with mcp.lifespan():
            yield
        if scheduler:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="assistant", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(SameOriginMiddleware, base_url=settings.base_url)
    app.state.settings = settings
    app.state.services = services
    app.state.db = services.db
    app.state.checkins = services.checkins
    app.state.tasks = services.tasks
    app.state.mcp = mcp

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(SetupRequired)
    async def _setup_required(request: Request, exc: SetupRequired):
        return RedirectResponse("/configurar", status_code=303)

    app.mount("/static", VersionedStatic(keep=not settings.dev_mode), name="static")
    app.include_router(router)
    app.include_router(auth_router)
    app.include_router(mcp_router)
    app.include_router(task_router)
    app.include_router(finance_router)
    # Last: /mcp, the OAuth endpoints (/register, /authorize, /token, /revoke) and
    # the .well-known discovery documents, served by the MCP SDK.
    app.mount("/", mcp_app)
    return app
