"""Consent page for MCP clients (OAuth) and AI connections in Ajustes."""

from __future__ import annotations

from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..auth.sessions import current_user
from .routes import page_user, render

router = APIRouter()


@router.get("/mcp/autorizar", response_class=HTMLResponse)
async def consent_page(request: Request, req: str = ""):
    user = current_user(request)
    if user is None:
        here = f"/mcp/autorizar?req={quote(req)}"
        return RedirectResponse(f"/login?next={quote(here, safe='')}", status_code=303)
    pending = await request.app.state.mcp.oauth.pending(req)
    if pending is None:
        return render(
            request,
            "erro.html",
            message="Este pedido de acesso expirou. Volte ao aplicativo de IA e conecte de novo.",
            status_code=400,
            nav=None,
        )
    response = render(
        request,
        "mcp_autorizar.html",
        pending=pending,
        redirect_host=urlsplit(str(pending.params.redirect_uri)).netloc,
        user=user,
        nav=None,
    )
    # Never inside another site's frame (no clickjacking into "Permitir").
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return response


@router.post("/mcp/autorizar")
async def consent_decision(request: Request):
    user = current_user(request)
    form = await request.form()
    req = str(form.get("req", ""))
    if user is None:
        return RedirectResponse(f"/mcp/autorizar?req={quote(req)}", status_code=303)
    oauth = request.app.state.mcp.oauth
    pending = await oauth.pending(req)
    if pending is None:
        return render(
            request,
            "erro.html",
            message="Este pedido de acesso expirou. Volte ao aplicativo de IA e conecte de novo.",
            status_code=400,
            nav=None,
        )
    allow = form.get("decision") == "permitir"
    url = await oauth.decide(pending, allow, user["email"])
    if allow:
        request.app.state.services.vault.audit(
            user["email"], "mcp_connect", None, f"autorizou {pending.client_name}"
        )
    return RedirectResponse(url, status_code=303)


@router.post("/configuracoes/tokens", response_class=HTMLResponse)
async def create_token(request: Request):
    user = page_user(request)
    name = str((await request.form()).get("name", ""))
    oauth = request.app.state.mcp.oauth
    try:
        token = oauth.create_manual(name, user["email"])
    except ValueError as exc:
        return RedirectResponse(f"/configuracoes?erro={quote(str(exc))}#ia", status_code=303)
    request.app.state.services.vault.audit(user["email"], "mcp_token", None, f"gerou {name}")
    return render(
        request,
        "mcp_token.html",
        token=token,
        token_name=name.strip(),
        mcp_url=request.app.state.settings.base_url.rstrip("/") + "/mcp",
        nav="configuracoes",
    )


@router.post("/configuracoes/conexoes/{connection_id}/revogar")
def revoke_connection(request: Request, connection_id: int):
    user = page_user(request)
    if request.app.state.mcp.oauth.revoke(connection_id):
        request.app.state.services.vault.audit(
            user["email"], "mcp_revoke", None, f"revogou conexão {connection_id}"
        )
    return RedirectResponse("/configuracoes?msg=Conex%C3%A3o+revogada#ia", status_code=303)
