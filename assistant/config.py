"""Process settings, read from environment variables (or a local .env file).

Personal values never have defaults here: everything user-specific comes from
the environment or from the vault's `_sistema/config.yaml`.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    base_url: str = "http://localhost:8000"
    storage: Literal["local", "onedrive"] = "local"
    local_vault_path: Path | None = None
    data_dir: Path = Path("./data")
    dev_mode: bool = False
    session_secret: str = ""
    allowed_users: str = ""
    dev_login_code: str = ""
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

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.dev_mode and self.storage != "local":
            raise ValueError("DEV_MODE=true is only allowed with STORAGE=local")
        if self.storage == "local" and self.local_vault_path is None:
            raise ValueError("LOCAL_VAULT_PATH is required when STORAGE=local")
        if not self.dev_mode and not self.session_secret:
            raise ValueError("SESSION_SECRET is required outside DEV_MODE")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
