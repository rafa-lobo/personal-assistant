"""Microsoft sign-in (authorization code flow with PKCE, via msal).

The same sign-in grants access to OneDrive. The token cache of the account that
owns the vault is stored encrypted (Fernet, ENCRYPTION_KEY) in SQLite; other
allowed accounts can sign in to the app but never replace the owner's tokens.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import msal
from cryptography.fernet import Fernet, InvalidToken

from ..storage.base import NotConnected

log = logging.getLogger(__name__)

# msal adds openid, profile and offline_access by itself (they are reserved).
SCOPES = ["Files.ReadWrite", "User.Read"]
FLOW_TTL_SECONDS = 15 * 60

AppFactory = Callable[[msal.SerializableTokenCache], Any]


def safe_next(url: str | None) -> str | None:
    """Only local paths: never redirect to another site after sign-in."""
    if not url or not url.startswith("/") or url.startswith("//") or "\\" in url:
        return None
    return url


class AuthError(Exception):
    """Sign-in failed; the message is shown to the user (Portuguese)."""


@dataclass(frozen=True)
class SignIn:
    user_id: str
    email: str
    name: str | None
    cache: msal.SerializableTokenCache
    next_url: str | None = None


class MicrosoftAuth:
    def __init__(
        self,
        db,
        *,
        client_id: str,
        client_secret: str,
        authority: str,
        encryption_key: str,
        redirect_uri: str,
        app_factory: AppFactory | None = None,
    ):
        self.db = db
        self.redirect_uri = redirect_uri
        self._fernet = Fernet(encryption_key.encode()) if encryption_key else None
        self._factory = app_factory or (
            lambda cache: msal.ConfidentialClientApplication(
                client_id,
                client_credential=client_secret,
                authority=authority,
                token_cache=cache,
            )
        )
        self._lock = threading.Lock()
        self._owner_app: Any = None
        self._owner_cache: msal.SerializableTokenCache | None = None

    # ---- sign-in ---------------------------------------------------------------

    def begin(self, next_url: str | None = None) -> str:
        """Start a flow and return the Microsoft URL to send the browser to."""
        app = self._factory(msal.SerializableTokenCache())
        flow = app.initiate_auth_code_flow(
            SCOPES, redirect_uri=self.redirect_uri, prompt="select_account"
        )
        flow = dict(flow, _next=safe_next(next_url))
        now = time.time()
        with self.db.connect() as conn:
            conn.execute("DELETE FROM oauth_flows WHERE created_at < ?", (now - FLOW_TTL_SECONDS,))
            conn.execute(
                "INSERT INTO oauth_flows (state, flow_json, created_at) VALUES (?, ?, ?)",
                (flow["state"], json.dumps(flow), now),
            )
        return flow["auth_uri"]

    def complete(self, params: dict[str, str]) -> SignIn:
        """Finish a flow with the query parameters Microsoft sent to the callback."""
        if params.get("error"):
            raise AuthError("A Microsoft recusou a entrada. Tente de novo.")
        state = params.get("state", "")
        row = self.db.query_one(
            "SELECT flow_json, created_at FROM oauth_flows WHERE state = ?", (state,)
        )
        self.db.execute("DELETE FROM oauth_flows WHERE state = ?", (state,))
        if row is None or time.time() - row["created_at"] > FLOW_TTL_SECONDS:
            raise AuthError("O link de entrada expirou. Tente de novo.")
        cache = msal.SerializableTokenCache()
        app = self._factory(cache)
        flow = json.loads(row["flow_json"])
        next_url = flow.pop("_next", None)
        try:
            result = app.acquire_token_by_auth_code_flow(flow, params)
        except ValueError as exc:  # state mismatch and similar
            raise AuthError("Não foi possível confirmar a entrada. Tente de novo.") from exc
        if "error" in result or "id_token_claims" not in result:
            log.warning("Microsoft sign-in failed: %s", result.get("error"))
            raise AuthError("Não foi possível entrar com a Microsoft. Tente de novo.")
        claims = result["id_token_claims"]
        email = str(claims.get("preferred_username") or claims.get("email") or "").lower()
        if not email:
            raise AuthError("A conta Microsoft não informou um e-mail.")
        user_id = str(claims.get("oid") or claims.get("sub"))
        return SignIn(
            user_id=user_id, email=email, name=claims.get("name"), cache=cache, next_url=next_url
        )

    # ---- OneDrive owner tokens ---------------------------------------------------

    def owner_email(self) -> str | None:
        row = self.db.query_one("SELECT owner_email FROM oauth_tokens WHERE id = 1")
        return row["owner_email"] if row else None

    @property
    def connected(self) -> bool:
        return self.owner_email() is not None

    def save_owner(self, email: str, cache: msal.SerializableTokenCache) -> None:
        if self._fernet is None:
            raise AuthError("ENCRYPTION_KEY não configurada.")
        with self._lock:
            self._persist(email, cache)
            self._owner_app = None  # rebuilt from the new cache on next use

    def _persist(self, email: str, cache: msal.SerializableTokenCache) -> None:
        blob = self._fernet.encrypt(cache.serialize().encode())
        now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.db.execute(
            "INSERT INTO oauth_tokens (id, owner_email, cache_encrypted, updated_at)"
            " VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET"
            " owner_email = excluded.owner_email, cache_encrypted = excluded.cache_encrypted,"
            " updated_at = excluded.updated_at",
            (email.lower(), blob, now),
        )

    def disconnect(self) -> None:
        with self._lock:
            self.db.execute("DELETE FROM oauth_tokens WHERE id = 1")
            self._owner_app = None

    def access_token(self, force_refresh: bool = False) -> str:
        """A Graph access token for the owner, refreshed silently by msal."""
        expired = NotConnected(
            "A conexão com o OneDrive expirou. Entre de novo com a conta Microsoft."
        )
        with self._lock:
            row = self.db.query_one(
                "SELECT owner_email, cache_encrypted FROM oauth_tokens WHERE id = 1"
            )
            if row is None or self._fernet is None:
                raise NotConnected("Nenhuma conta do OneDrive conectada.")
            if self._owner_app is None:
                cache = msal.SerializableTokenCache()
                try:
                    cache.deserialize(self._fernet.decrypt(row["cache_encrypted"]).decode())
                except InvalidToken as exc:
                    raise NotConnected(
                        "Não foi possível ler os tokens salvos (ENCRYPTION_KEY mudou?)."
                        " Entre de novo com a conta Microsoft."
                    ) from exc
                self._owner_cache = cache
                self._owner_app = self._factory(cache)
            app, cache = self._owner_app, self._owner_cache
            accounts = [
                a
                for a in app.get_accounts()
                if str(a.get("username", "")).lower() == row["owner_email"]
            ]
            if not accounts:
                raise expired
            result = app.acquire_token_silent(
                SCOPES, account=accounts[0], force_refresh=force_refresh
            )
            if not result or "access_token" not in result:
                raise expired
            if cache.has_state_changed:
                self._persist(row["owner_email"], cache)
                cache.has_state_changed = False
            return result["access_token"]
