"""Reminder engine (spec §8): runs every minute and sends the pushes that are due.

For each active task, the occurrence key is (task id, due moment). An occurrence
is pushed at the due moment, then every `insistir` until `insistir_max` pushes;
after that it is marked `sem_resposta` (the task stays overdue on Hoje).
Completing, snoozing or changing a task resolves its open occurrence.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from dataclasses import dataclass

from ..checkin.service import CheckinService
from ..finance.derived import Derived
from ..finance.model import CONFIRMED, HISTORY
from ..finance.purchases import purchases
from ..finance.service import LIVE, view
from ..runtime import Runtime
from ..tasks.model import WAITING, Task, as_date
from ..tasks.schedule import due_moment, nag_settings, routine_due
from ..web.formatting import short_date
from .push import PushSender

log = logging.getLogger(__name__)
FMT = "%Y-%m-%d %H:%M"


@dataclass
class Candidate:
    task: Task
    due: dt.datetime
    occurrence_id: int


def in_silence(t: dt.time, start: dt.time, end: dt.time) -> bool:
    if start == end:
        return False
    if start < end:
        return start <= t < end
    return t >= start or t < end  # crosses midnight


def _hhmm(value: str) -> dt.time:
    h, m = str(value).split(":")
    return dt.time(int(h), int(m))


def _utc(now: dt.datetime) -> str:
    return now.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class ReminderEngine:
    def __init__(self, db, runtime: Runtime, sender: PushSender, checkins: CheckinService):
        self.db = db
        self.runtime = runtime
        self.sender = sender
        self.checkins = checkins

    # ---- helpers -----------------------------------------------------------

    def _active_tasks(self) -> list[Task]:
        rows = self.db.query(
            "SELECT t.path, f.frontmatter FROM tasks t JOIN files f ON f.path = t.path"
            " WHERE t.status IN ('aberta', 'aguardando') AND t.id IS NOT NULL"
        )
        tasks = []
        for row in rows:
            task, errors = self.runtime.task_validator.validate(
                row["path"], json.loads(row["frontmatter"])
            )
            if task and not errors:
                tasks.append(task)
        return tasks

    def _occurrence(self, task_id: str, due: dt.datetime) -> dict:
        key = due.strftime(FMT)
        with self.db.connect() as conn:
            # Any other open occurrence of this task is obsolete (task was edited/snoozed).
            conn.execute(
                "UPDATE reminder_occurrences SET resolution = 'alterada', resolved_at = ?"
                " WHERE task_id = ? AND due_at != ? AND resolution IS NULL",
                (_utc(dt.datetime.now(dt.UTC)), task_id, key),
            )
            conn.execute(
                "INSERT OR IGNORE INTO reminder_occurrences (task_id, due_at) VALUES (?, ?)",
                (task_id, key),
            )
            row = conn.execute(
                "SELECT * FROM reminder_occurrences WHERE task_id = ? AND due_at = ?",
                (task_id, key),
            ).fetchone()
        return dict(row)

    def _resolve(self, occurrence_id: int, resolution: str) -> None:
        self.db.execute(
            "UPDATE reminder_occurrences SET resolution = ?, resolved_at = ? WHERE id = ?",
            (resolution, _utc(dt.datetime.now(dt.UTC)), occurrence_id),
        )

    def payload(self, task: Task, due: dt.datetime, today: dt.date) -> dict:
        data = {"title": task.title, "tag": task.id, "renotify": True, "taskId": task.id}
        data["occurrence"] = due.strftime(FMT)  # an action on this push is about this one only
        if task.is_routine:
            data.update(
                body="Toque para preencher",
                url=f"/checkin?d={today.isoformat()}&t={task.form}",
                actions=[],
            )
        elif task.status == WAITING:
            days = (today - as_date(task.waiting_since)).days
            who = f" {task.waiting_for}" if task.waiting_for else ""
            data.update(
                body=f"Aguardando{who} há {days} {'dia' if days == 1 else 'dias'}",
                url=f"/t/{task.id}",
                actions=[
                    {"action": "resume", "title": "Retomar"},
                    {"action": "still_waiting", "title": "Ainda esperando"},
                ],
            )
        else:
            if due.date() >= today:
                body = f"Hoje às {due:%H:%M}" if due.date() == today else short_date(due.date())
            else:
                body = f"Atrasada desde {due:%d/%m}"
            data.update(
                body=body,
                url=f"/t/{task.id}",
                actions=[
                    {"action": "done", "title": "Feito"},
                    {"action": "snooze1h", "title": "Adiar 1h"},
                ],
            )
        return data

    # ---- finance review ----------------------------------------------------

    def review_payload(self, now: dt.datetime) -> dict | None:
        """The daily "waiting for your review": a count, never amounts or descriptions."""
        cfg = self.runtime.config
        if not cfg.finance_enabled:
            return None
        local = now.astimezone(self.runtime.tz).replace(tzinfo=None, second=0, microsecond=0)
        silence = cfg.data["silencio"]
        quiet_start, quiet_end = _hhmm(silence["inicio"]), _hhmm(silence["fim"])
        review = cfg.data["financas"]["revisao"]
        at = _hhmm(review["lembrar"])
        if in_silence(at, quiet_start, quiet_end):
            at = quiet_end  # otherwise a time inside the quiet period would never be sent
        if local.time() < at or in_silence(local.time(), quiet_start, quiet_end):
            return None
        tried = self.db.query_one(
            "SELECT attempted_at, result FROM finance_alerts WHERE day = ?",
            (local.date().isoformat(),),
        )
        if tried and (
            tried["result"] == "ok" or tried["attempted_at"] > _utc(now - dt.timedelta(hours=1))
        ):
            return None
        cutoff = local.date() - dt.timedelta(days=int(review["dias"]))
        rows = self.db.query(
            f"SELECT t.* FROM finance_transactions t WHERE {LIVE}"
            " AND t.state != ? AND COALESCE(t.batch, '') != ? AND t.date <= ?",
            (CONFIRMED, HISTORY, cutoff.isoformat()),
        )
        settled = Derived(self.db, self.runtime.holidays).links.settled
        waiting = [view(r) for r in rows if r["id"] not in settled]
        n = len(purchases(waiting))  # a purchase in installments is one
        if not n:
            return None
        return {
            "title": "Finanças para revisar",
            "body": f"{n} lançamento esperando por você"
            if n == 1
            else f"{n} lançamentos esperando por você",
            "tag": "financas-revisao",
            "renotify": True,
            "url": "/financas/revisar",
            "actions": [],
        }

    def _send_review(self, now: dt.datetime, payload: dict) -> None:
        result = self.sender.send(payload)
        day = now.astimezone(self.runtime.tz).date().isoformat()
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO finance_alerts (day, attempted_at, result) VALUES (?, ?, ?)"
                " ON CONFLICT(day) DO UPDATE SET attempted_at = excluded.attempted_at,"
                " result = excluded.result",
                (day, _utc(now), result),
            )
            conn.execute(
                "INSERT INTO notifications (task_id, sent_at, result) VALUES (NULL, ?, ?)",
                (_utc(now), result),
            )
        if result.startswith("erro"):
            log.warning("finance review push failed")

    # ---- main loop ---------------------------------------------------------

    def due_candidates(self, now: dt.datetime) -> list[Candidate]:
        cfg = self.runtime.config
        local = now.astimezone(self.runtime.tz).replace(tzinfo=None, second=0, microsecond=0)
        today = local.date()
        silence = cfg.data["silencio"]
        quiet_start, quiet_end = _hhmm(silence["inicio"]), _hhmm(silence["fim"])
        out: list[Candidate] = []
        for task in self._active_tasks():
            if task.is_routine:
                due = routine_due(task, cfg, today)
                if due is None:
                    continue
                if self.checkins.is_complete(today, task.form):
                    if due <= local:
                        occ = self._occurrence(task.id, due)
                        if occ["resolution"] is None:
                            self._resolve(occ["id"], "feita")
                    continue
            else:
                due = due_moment(task, cfg)
            if due is None or due > local:
                continue
            occ = self._occurrence(task.id, due)
            if occ["resolution"] is not None:
                continue
            nag, nag_max = nag_settings(task, cfg)
            sent = occ["attempts"]
            if sent >= nag_max:
                self._resolve(occ["id"], "sem_resposta")
                continue
            next_at = due if sent == 0 or nag is None else nag.add(due, sent)
            if local < next_at:
                continue
            if not task.ignore_silence and in_silence(local.time(), quiet_start, quiet_end):
                continue  # goes out when the quiet period ends
            out.append(Candidate(task, due, occ["id"]))
        return out

    def run(self, now: dt.datetime | None = None) -> list[dict]:
        """Evaluate and send. Returns the payloads sent (for tests and logs)."""
        now = now or dt.datetime.now(dt.UTC)
        if not self.sender.enabled or not self.sender.has_devices():
            return []
        candidates = self.due_candidates(now)
        review = self.review_payload(now)
        if not candidates and not review:
            return []
        today = now.astimezone(self.runtime.tz).date()
        limit = int(self.runtime.config.data["notificacoes"]["max_por_hora"])
        hour_ago = _utc(now - dt.timedelta(hours=1))
        recent = self.db.query_one(
            "SELECT COUNT(*) AS n FROM notifications WHERE sent_at > ? AND result = 'ok'",
            (hour_ago,),
        )["n"]
        budget = limit - recent
        if budget <= 0:
            return []
        if review and candidates and budget == 1:
            review = None  # tasks first: it goes out when the hourly limit frees up
        if review:
            budget -= 1
        if len(candidates) <= budget:
            singles, summarized = candidates, []
        else:
            singles, summarized = candidates[: budget - 1], candidates[budget - 1 :]

        sent: list[dict] = []
        for c in singles:
            payload = self.payload(c.task, c.due, today)
            self._record(now, c, self.sender.send(payload))
            sent.append(payload)
        if summarized:
            payload = {
                "title": f"{len(summarized)} lembretes pendentes",
                "body": "Toque para ver",
                "tag": "resumo",
                "renotify": True,
                "url": "/tarefas/lembretes",
                "actions": [],
            }
            result = self.sender.send(payload)
            for c in summarized:
                self._record(now, c, result, summary=True)
            self.db.execute(
                "INSERT INTO notifications (task_id, sent_at, result) VALUES (NULL, ?, ?)",
                (_utc(now), result),
            )
            sent.append(payload)
        if review:
            self._send_review(now, review)
            sent.append(review)
        return sent

    def _record(self, now: dt.datetime, c: Candidate, result: str, summary: bool = False) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE reminder_occurrences SET attempts = attempts + 1, last_sent_at = ?"
                " WHERE id = ?",
                (_utc(now), c.occurrence_id),
            )
            # The summary counts once against the hourly limit, not once per task.
            conn.execute(
                "INSERT INTO notifications (task_id, occurrence_id, sent_at, result)"
                " VALUES (?, ?, ?, ?)",
                (c.task.id, c.occurrence_id, _utc(now), result if not summary else "resumo"),
            )
        if result.startswith("erro"):
            log.warning("push failed for task %s: %s", c.task.id, result)
