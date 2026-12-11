"""Configuration read from the vault at runtime (config, check-in schema, holidays).

Reloaded whenever one of these files changes. A broken file is reported as a
problem and the last valid version stays in use.
"""

from __future__ import annotations

import json
import os
import threading

from jsonschema.exceptions import SchemaError as SchemaValidationError

from .checkin.schema import CheckinSchema, SchemaError
from .checkin.workday import Holidays
from .storage.base import NotFound, Storage
from .tasks.model import TaskValidator
from .vault.config import CONFIG_PATH, ConfigError, VaultConfig
from .vault.frontmatter import Document, FrontmatterError, normalize_newlines


class Runtime:
    def __init__(self, storage: Storage, environ: dict[str, str] | None = None):
        self.storage = storage
        self.environ = dict(os.environ) if environ is None else environ
        self.config = VaultConfig.load(None, self.environ)
        self.schema: CheckinSchema | None = None
        self.holidays = Holidays()
        self.task_validator = TaskValidator()
        self.errors: dict[str, str] = {}
        self._lock = threading.Lock()

    @property
    def tz(self):
        return self.config.tz

    def watched_paths(self) -> set[str]:
        return {
            CONFIG_PATH,
            self.config.folder("schema_checkin"),
            self.config.folder("feriados"),
            self.task_schema_path,
        }

    @property
    def task_schema_path(self) -> str:
        return f"{self.config.folder('tipos')}/tarefa.json"

    def _read(self, path: str) -> str | None:
        try:
            data, _ = self.storage.read(path)
        except NotFound:
            return None
        return normalize_newlines(data.decode("utf-8"))

    def reload(self) -> None:
        with self._lock:
            errors: dict[str, str] = {}
            try:
                self.config = VaultConfig.load(self._read(CONFIG_PATH), self.environ)
            except (ConfigError, UnicodeDecodeError) as exc:
                errors[CONFIG_PATH] = str(exc)

            schema_path = self.config.folder("schema_checkin")
            try:
                text = self._read(schema_path)
                if text is None:
                    errors[schema_path] = "schema do check-in não encontrado"
                else:
                    self.schema = CheckinSchema.from_json(text)
            except (SchemaError, UnicodeDecodeError) as exc:
                errors[schema_path] = str(exc)

            holidays_path = self.config.folder("feriados")
            try:
                text = self._read(holidays_path)
                self.holidays = (
                    Holidays.from_frontmatter(Document.parse(text).data()) if text else Holidays()
                )
            except (FrontmatterError, UnicodeDecodeError) as exc:
                errors[holidays_path] = str(exc)
            try:
                text = self._read(self.task_schema_path)
                self.task_validator = TaskValidator(json.loads(text) if text else None)
            except (ValueError, SchemaValidationError, UnicodeDecodeError) as exc:
                errors[self.task_schema_path] = f"schema de tarefa inválido: {exc}"
            self.errors = errors
