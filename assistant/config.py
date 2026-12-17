"""Process settings, read from environment variables (or a local .env file).

Personal values never have defaults here: everything user-specific comes from
the environment or from the vault's `_sistema/config.yaml`.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # ASSISTANT_ENV_FILE picks another env file (e.g. .env.onedrive) for local runs.
    model_config = SettingsConfigDict(
        env_file=os.environ.get("ASSISTANT_ENV_FILE", ".env"),
        extra="ignore",
        hide_input_in_errors=True,  # never echo secrets in startup errors
    )

    base_url: str = "http://localhost:8000"
    storage: Literal["local", "onedrive"] = "local"
    local_vault_path: Path | None = None
    data_dir: Path = Path("./data")
    dev_mode: bool = False
    session_secret: str = ""
    allowed_users: str = ""
    dev_login_code: str = ""
    # Microsoft sign-in and OneDrive (one Entra app registration)
    ms_client_id: str = ""
    ms_client_secret: str = ""
    ms_authority: str = "https://login.microsoftonline.com/consumers"
    encryption_key: str = ""
    # Optional: drive-relative vault folder ("Documentos/MyVault"). When unset,
    # the folder is chosen in the app after the first sign-in.
    onedrive_vault_path: str = ""
    # Pluggy (Open Finance), for finance. Nothing is imported until the owner connects
    # each account in the app.
    pluggy_client_id: str = ""
    pluggy_client_secret: str = ""
    pluggy_item_ids: str = ""  # comma separated
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = ""

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def allowed_user_list(self) -> list[str]:
        return [u.strip().lower() for u in self.allowed_users.split(",") if u.strip()]

    @property
    def db_path(self) -> Path:
        return self.data_dir / "assistant.db"

    @property
    def mirror_dir(self) -> Path:
        return self.data_dir / "espelho"

    @property
    def microsoft_enabled(self) -> bool:
        return bool(self.ms_client_id and self.ms_client_secret)

    @property
    def redirect_uri(self) -> str:
        return self.base_url.rstrip("/") + "/auth/callback"

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.dev_mode and self.storage != "local":
            raise ValueError("DEV_MODE=true is only allowed with STORAGE=local")
        if self.storage == "local" and self.local_vault_path is None:
            raise ValueError("LOCAL_VAULT_PATH is required when STORAGE=local")
        if not self.dev_mode and not self.session_secret:
            raise ValueError("SESSION_SECRET is required outside DEV_MODE")
        if not self.dev_mode and not self.microsoft_enabled:
            raise ValueError("MS_CLIENT_ID and MS_CLIENT_SECRET are required outside DEV_MODE")
        if self.microsoft_enabled and not self.allowed_user_list:
            raise ValueError("ALLOWED_USERS is required with Microsoft sign-in")
        if self.storage == "onedrive":
            if not self.microsoft_enabled:
                raise ValueError("STORAGE=onedrive requires MS_CLIENT_ID and MS_CLIENT_SECRET")
            if not self.encryption_key:
                raise ValueError("STORAGE=onedrive requires ENCRYPTION_KEY")
        volume = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
        if volume and not self.data_dir.resolve().is_relative_to(Path(volume).resolve()):
            raise ValueError(
                f"DATA_DIR ({self.data_dir}) is outside the Railway volume ({volume}),"
                f" so the database would be lost on every deploy. Set DATA_DIR={volume}"
            )
        if self.encryption_key:
            from cryptography.fernet import Fernet

            try:
                Fernet(self.encryption_key.encode())
            except ValueError as exc:
                raise ValueError(
                    "ENCRYPTION_KEY is not a valid Fernet key"
                    " (generate one with: python -m assistant secrets)"
                ) from exc
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
