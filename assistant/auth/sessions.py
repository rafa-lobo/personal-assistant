"""Browser sessions: a random token in an HttpOnly cookie, stored hashed in SQLite."""

from __future__ import annotations

import datetime as dt
import hashlib
import secrets

from fastapi import Request

COOKIE_NAME = "assistant_session"
SESSION_DAYS = 365
DEV_USER = {"id": "dev", "email": "dev@localhost", "name": "Desenvolvimento"}


class LoginRequired(Exception):
    """Raised by page routes without a session; handled as a redirect to /login."""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _utc(delta_days: int = 0) -> str:
    return (dt.datetime.now(dt.UTC) + dt.timedelta(days=delta_days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert_user(db, user_id: str, email: str, name: str | None) -> None:
    db.execute(
        "INSERT INTO users (id, email, name) VALUES (?, ?, ?)"
        " ON CONFLICT(id) DO UPDATE SET email = excluded.email, name = excluded.name",
        (user_id, email.lower(), name),
    )


def create_session(db, user_id: str, user_agent: str | None) -> str:
    token = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO sessions (token_hash, user_id, expires_at, user_agent) VALUES (?, ?, ?, ?)",
        (_hash(token), user_id, _utc(SESSION_DAYS), (user_agent or "")[:200]),
    )
    return token


def delete_session(db, token: str | None) -> None:
    if token:
        db.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))


def session_user(db, token: str | None) -> dict | None:
    if not token:
        return None
    row = db.query_one(
        "SELECT u.id, u.email, u.name FROM sessions s JOIN users u ON u.id = s.user_id"
        " WHERE s.token_hash = ? AND s.expires_at > ?",
        (_hash(token), _utc()),
    )
    return dict(row) if row else None


def current_user(request: Request) -> dict | None:
    """The signed-in vault owner. A session of any other account counts as none."""
    state = request.app.state
    user = session_user(state.db, request.cookies.get(COOKIE_NAME))
    return user if user and state.services.is_owner(user["email"]) else None


def set_session_cookie(response, token: str, secure: bool) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
