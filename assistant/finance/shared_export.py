"""Publish monthly reports after the vault sync, with retryable per-file state."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import threading
from dataclasses import asdict

from ..vault.config import CONFIG_PATH
from ..vault.paths import canonical, shared_export_folder
from .model import FinanceError, add_months, parse_month
from .shared_report import ZONE, read_events, report
from .shared_workbook import workbook

log = logging.getLogger(__name__)
FORMAT_VERSION = 1


class SharedFinanceExport:
    def __init__(self, finance, bank_batch):
        self.finance = finance
        self.vault = finance.vault
        self.db = finance.db
        self.runtime = finance.runtime
        self.bank_batch = bank_batch
        self._running = threading.Lock()

    @property
    def enabled(self):
        return (
            self.finance.enabled
            and self.runtime.config.data["financas"]["exportacao_compartilhada"]["ativa"]
        )

    def automatic(self):
        if self.enabled:
            self.run()

    def status(self):
        state = self.db.query_one(
            "SELECT attempted_at, last_success, error FROM shared_finance_export_run WHERE id = 1"
        )
        folder = shared_export_folder(self.runtime.config)
        files = self.db.query("SELECT path, generated_at FROM shared_finance_exports ORDER BY path")
        return {
            "enabled": self.enabled,
            **(
                dict(state)
                if state
                else {"attempted_at": None, "last_success": None, "error": None}
            ),
            "months": {
                row["path"][-12:-5]: row["generated_at"]
                for row in files
                if canonical(row["path"].rsplit("/", 1)[0]) == canonical(folder or "")
            },
        }

    def clear(self):
        with self.db.connect() as conn:
            conn.execute("DELETE FROM shared_finance_export_run")
            conn.execute("DELETE FROM shared_finance_exports")

    def run(self, month="all", *, dry_run=False, force=False):
        if not self.enabled:
            raise FinanceError("Ative financas.exportacao_compartilhada no vault.")
        now = dt.datetime.now(ZONE).replace(second=0, microsecond=0)
        if month == "current":
            month = now.strftime("%Y-%m")
        if month != "all":
            parse_month(month)
        result = {"dry_run": dry_run, "months": {}, "error": None}
        if not self._running.acquire(blocking=False):
            return {**result, "error": "Uma exportação já está em andamento."}
        try:
            try:
                self._publish(month, now, dry_run, force, result)
            except FinanceError as exc:
                result["error"] = str(exc)
                log.warning("shared finance export refused: %s", type(exc).__name__)
            except Exception as exc:
                result["error"] = f"Falha na exportação ({type(exc).__name__})."
                log.warning("shared finance export failed: %s", type(exc).__name__)
            if not dry_run and not result.pop("busy", False):
                self._record(now, result["error"])
            result.pop("busy", None)
            return result
        finally:
            self._running.release()

    def _record(self, now, error):
        try:
            stamp = now.isoformat()
            self.db.execute(
                "INSERT INTO shared_finance_export_run (id, attempted_at, last_success, error)"
                " VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET"
                " attempted_at = excluded.attempted_at, error = excluded.error,"
                " last_success = COALESCE(excluded.last_success, last_success)",
                (stamp, stamp if error is None else None, error),
            )
        except Exception as exc:
            log.warning("cannot record shared finance export: %s", type(exc).__name__)

    def _publish(self, month, now, dry_run, force, result):
        runtime_config = self.runtime.config
        if CONFIG_PATH in self.runtime.errors:
            raise FinanceError("Corrija a configuração do vault antes de exportar.")
        config = runtime_config.data["financas"]["exportacao_compartilhada"]
        folder = shared_export_folder(runtime_config)
        first = str(config["inicio"])[:7]
        if month != "all" and month < first:
            raise FinanceError("O mês pedido é anterior ao início da exportação.")
        # The bank calls vault sync before its batch is complete.
        if not self.bank_batch.acquire(blocking=False):
            result["busy"] = True
            result["error"] = "Sincronização bancária em andamento. Tente novamente."
            return
        try:
            with self.finance.lock, self.db.connect() as conn:
                conn.execute("BEGIN")
                events, operations, updated, skipped, invalid = read_events(
                    self.finance, config, self.runtime.holidays
                )
        finally:
            self.bank_batch.release()
        if skipped:
            log.warning("shared finance export omitted %d ambiguous rows", skipped)
        result["skipped"] = skipped

        basename = folder.rsplit("/", 1)[-1]
        storage = self.vault.storage
        known = {
            m.path[-12:-5]: m
            for m in storage.list_all()
            if canonical(m.path.rsplit("/", 1)[0]) == canonical(folder)
            and re.fullmatch(
                re.escape(basename) + r"-(\d{4}-(?:0[1-9]|1[0-2]))\.xlsx",
                m.path.rsplit("/", 1)[-1],
                flags=re.IGNORECASE,
            )
        }
        if invalid:
            result["error"] = (
                "Confira as contas autorizadas: há contas ausentes ou de investimento."
            )
            log.warning("shared finance export omitted %d invalid configured accounts", invalid)
            if not known:
                return
        if month == "all":
            # Also visit existing months, even before a moved cutoff or after the last event.
            months = set(known)
            end = max(
                [
                    first,
                    now.strftime("%Y-%m"),
                    *(e.competence for e in events),
                    *(e.day.isoformat()[:7] for e in events),
                ]
            )
            key = first
            while key <= end:
                months.add(key)
                if key == end:
                    break
                key = add_months(key, 1)
        else:
            months = {month}
        if invalid:
            # Scrub older copies also when a previously allow-listed account is deleted.
            months = set(known)
        saved = {row["path"]: row for row in self.db.query("SELECT * FROM shared_finance_exports")}
        for key in sorted(months):
            path = f"{folder}/{basename}-{key}.xlsx"
            data = report(key, events, operations, updated)
            encoded = json.dumps([FORMAT_VERSION, asdict(data)], ensure_ascii=False, default=str)
            digest = hashlib.sha256(encoded.encode()).hexdigest()
            current = known.get(key)
            old = saved.get(path)
            if (
                not force
                and current
                and old
                and (old["content_hash"] == digest and old["version"] == current.version)
            ):
                result["months"][key] = "unchanged"
                continue
            if dry_run:
                result["months"][key] = "would_update"
                continue
            # Never write a report derived under a previous destination or allow-list.
            if self.runtime.config is not runtime_config:
                raise FinanceError("A configuração mudou durante a exportação. Tente novamente.")
            try:
                payload = workbook(data, now.replace(tzinfo=None))
                written = self.vault.write_shared_workbook(
                    key, payload, current.version if current else None
                )
                self.db.execute(
                    "INSERT INTO shared_finance_exports (path, content_hash, version, generated_at)"
                    " VALUES (?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET"
                    " content_hash = excluded.content_hash, version = excluded.version,"
                    " generated_at = excluded.generated_at",
                    (path, digest, written.version, now.isoformat()),
                )
                result["months"][key] = "updated"
            except Exception as exc:
                result["months"][key] = "failed"
                result["error"] = f"Falha na gravação ({type(exc).__name__})."
                log.warning("shared finance workbook write failed: %s", type(exc).__name__)
