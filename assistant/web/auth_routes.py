"""Microsoft sign-in and OneDrive setup (choosing the vault folder)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..auth.microsoft import AuthError
from ..auth.sessions import (
    LoginRequired,
    create_session,
    current_user,
    set_session_cookie,
    upsert_user,
)
from ..storage.base import StorageError
from .routes import login_render, render

router = APIRouter()


def _auth(request: Request):
    auth = request.app.state.services.auth
    if auth is None:
        raise HTTPException(status_code=404)
    return auth


@router.get("/auth/login")
def microsoft_login(request: Request, next: str | None = None):
    return RedirectResponse(_auth(request).begin(next), status_code=303)


@router.get("/auth/callback")
def microsoft_callback(request: Request):
    auth = _auth(request)
    services = request.app.state.services
    settings = request.app.state.settings
    try:
        sign_in = auth.complete(dict(request.query_params))
    except AuthError as exc:
        return login_render(request, str(exc), 400)
    # One vault, one person. With OneDrive, the first allowed account to sign in
    # becomes the owner; after that (and always with local storage) only the owner gets in.
    claiming = services.remote and auth.owner_email() is None
    if sign_in.email not in settings.allowed_user_list or not (
        claiming or services.is_owner(sign_in.email)
    ):
        return login_render(request, "Esta conta Microsoft não tem acesso a esta app.", 403)
    db = request.app.state.db
    upsert_user(db, sign_in.user_id, sign_in.email, sign_in.name)
    if services.remote:
        auth.save_owner(sign_in.email, sign_in.cache)
        services.connection_problem = None
    token = create_session(db, sign_in.user_id, request.headers.get("user-agent"))
    response = RedirectResponse(sign_in.next_url or "/", status_code=303)
    set_session_cookie(response, token, settings.secure_cookies)
    return response


def _setup_user(request: Request) -> dict:
    user = current_user(request)
    if user is None:
        raise LoginRequired()
    return user


@router.get("/configurar", response_class=HTMLResponse)
def setup_page(request: Request, pasta: str | None = None):
    user = _setup_user(request)
    services = request.app.state.services
    if not services.remote:
        return RedirectResponse("/", status_code=303)
    auth = services.auth
    owner = auth.owner_email()
    ctx = {
        "user": user,
        "owner": owner,
        "is_owner": owner == user["email"],
        "location": services.storage.location(),
        "env_path": services.settings.onedrive_vault_path,
        "ready": services.storage_ready,
        "current": None,
        "folders": [],
        "error": None,
        "nav": "configuracoes" if services.storage_ready else None,
    }
    if owner == user["email"] and not ctx["env_path"]:
        try:
            drive_id = services.storage.my_drive_id()
            ctx["current"] = services.storage.folder(drive_id, pasta)
            ctx["folders"] = services.storage.subfolders(drive_id, pasta)
        except StorageError as exc:
            ctx["error"] = str(exc)
    return render(request, "configurar.html", **ctx)


@router.post("/configurar/vault")
async def choose_vault(request: Request):
    user = _setup_user(request)
    services = request.app.state.services
    if not services.remote or services.auth.owner_email() != user["email"]:
        raise HTTPException(status_code=403, detail="só a conta dona do OneDrive escolhe o vault")
    if services.settings.onedrive_vault_path:
        raise HTTPException(status_code=409, detail="a pasta vem de ONEDRIVE_VAULT_PATH")
    item_id = str((await request.form()).get("item_id", ""))
    if not item_id:
        raise HTTPException(status_code=400, detail="pasta não informada")
    try:
        drive_id = services.storage.my_drive_id()
        folder = services.storage.folder(drive_id, item_id)
    except StorageError as exc:
        return render(request, "erro.html", message=str(exc), status_code=502, nav=None)
    if not folder.path:
        return render(
            request,
            "erro.html",
            message="Escolha uma pasta, não a raiz do OneDrive.",
            status_code=400,
            nav=None,
        )
    services.connect_vault(drive_id, folder.id, folder.path)
    services.start_background_sync()
    return RedirectResponse("/", status_code=303)
