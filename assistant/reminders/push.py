"""Web Push delivery (VAPID) to every subscribed device."""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPushException, webpush

log = logging.getLogger(__name__)


def generate_vapid_keys() -> tuple[str, str]:
    """(public applicationServerKey, private key), both base64url without padding."""
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_numbers().private_value.to_bytes(32, "big")
    public = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )

    def b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    return b64(public), b64(private)


class PushSender:
    def __init__(self, db, public_key: str, private_key: str, subject: str):
        self.db = db
        self.public_key = public_key
        self.private_key = private_key
        self.subject = subject

    @property
    def enabled(self) -> bool:
        return bool(self.public_key and self.private_key and self.subject)

    def has_devices(self) -> bool:
        return self.db.query_one("SELECT 1 FROM push_subscriptions LIMIT 1") is not None

    def subscribe(self, endpoint: str, p256dh: str, auth: str, device: str | None) -> None:
        self.db.execute(
            "INSERT INTO push_subscriptions (endpoint, p256dh, auth, device, created_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT(endpoint) DO UPDATE SET p256dh = excluded.p256dh,"
            " auth = excluded.auth, device = excluded.device",
            (endpoint, p256dh, auth, (device or "")[:120], _utc_now()),
        )

    def unsubscribe(self, endpoint: str) -> None:
        self.db.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))

    def send(self, payload: dict) -> str:
        """Send to all devices. Returns 'ok', 'sem_aparelho' or 'erro: ...'."""
        if not self.enabled:
            return "erro: push não configurado (VAPID)"
        subs = self.db.query("SELECT endpoint, p256dh, auth FROM push_subscriptions")
        if not subs:
            return "sem_aparelho"
        data = json.dumps(payload, ensure_ascii=False)
        delivered, errors = 0, []
        for sub in subs:
            info = {
                "endpoint": sub["endpoint"],
                "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
            }
            try:
                webpush(
                    subscription_info=info,
                    data=data,
                    vapid_private_key=self.private_key,
                    vapid_claims={"sub": self.subject},
                    ttl=4 * 3600,
                    timeout=10,
                )
                delivered += 1
            except WebPushException as exc:
                status = getattr(exc.response, "status_code", None)
                if status in (404, 410):
                    log.info("removing expired push subscription")
                    self.unsubscribe(sub["endpoint"])
                else:
                    errors.append(f"{status or type(exc).__name__}")
            except Exception as exc:  # network errors must not stop the engine
                errors.append(type(exc).__name__)
        if delivered:
            return "ok"
        return "erro: " + ", ".join(errors) if errors else "sem_aparelho"


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
