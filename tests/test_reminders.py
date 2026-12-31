import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from assistant.reminders.engine import ReminderEngine, in_silence

TZ = ZoneInfo("America/Sao_Paulo")
DAY = dt.date(2026, 10, 25)  # the example vault has no daily file for this date


class FakeSender:
    enabled = True

    def __init__(self):
        self.sent = []

    def has_devices(self):
        return True

    def send(self, payload):
        self.sent.append(payload)
        return "ok"


@pytest.fixture
def engine(services):
    sender = FakeSender()
    eng = ReminderEngine(services.db, services.runtime, sender, services.checkins)
    return eng, sender


def at(day: dt.date, hh: int, mm: int = 0) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hh, mm), tzinfo=TZ)


def only_tasks(services, keep: set[str]):
    """Keep only some tasks active, to test one rule at a time."""
    # Nothing to review either: that reminder goes out at 19:00, and some tests use the real clock.
    services.db.execute("UPDATE finance_transactions SET state = 'confirmada'")
    marks = ",".join("?" * len(keep))
    services.db.execute(
        f"UPDATE tasks SET status = 'feita' WHERE id NOT IN ({marks}) OR id IS NULL", tuple(keep)
    )


def test_silence_window():
    start, end = dt.time(23, 0), dt.time(7, 30)
    assert in_silence(dt.time(23, 30), start, end) and in_silence(dt.time(3, 0), start, end)
    assert not in_silence(dt.time(7, 30), start, end) and not in_silence(dt.time(12), start, end)
    assert in_silence(dt.time(13), dt.time(12), dt.time(14))


def test_checkin_routine_nags_and_stops_on_submit(services, engine):
    eng, sender = engine
    only_tasks(services, {"chkmatin"})  # routine: 09:00, nag every 2 hours, max 3
    assert eng.run(at(DAY, 8, 59)) == []
    first = eng.run(at(DAY, 9, 0))
    assert [p["title"] for p in first] == ["Check-in matinal"]
    assert first[0]["url"] == f"/checkin?d={DAY.isoformat()}&t=matinal"
    assert first[0]["actions"] == [] and first[0]["tag"] == "chkmatin"
    assert eng.run(at(DAY, 9, 1)) == []
    assert eng.run(at(DAY, 10, 59)) == []
    assert len(eng.run(at(DAY, 11, 0))) == 1
    services.checkins.submit(DAY, "matinal", {"modo": "descanso"}, actor="t")
    assert eng.run(at(DAY, 13, 0)) == []
    occ = services.db.query_one("SELECT attempts, resolution FROM reminder_occurrences")
    assert (occ["attempts"], occ["resolution"]) == (2, "feita")


def test_routine_gives_up_after_max(services, engine):
    eng, sender = engine
    only_tasks(services, {"chkmatin"})
    for hh in (9, 11, 13):
        assert len(eng.run(at(DAY, hh))) == 1
    assert eng.run(at(DAY, 15)) == []
    occ = services.db.query_one("SELECT resolution FROM reminder_occurrences")
    assert occ["resolution"] == "sem_resposta"


def test_quiet_hours_defer_to_end(services, engine):
    eng, sender = engine
    only_tasks(services, set())
    r = services.tasks.create("Tarde da noite", actor="t", when="2026-10-25 23:45")
    assert eng.run(at(DAY, 23, 45)) == []
    nxt = DAY + dt.timedelta(days=1)
    assert eng.run(at(nxt, 7, 29)) == []
    sent = eng.run(at(nxt, 7, 30))
    assert [p["tag"] for p in sent] == [r.task_id]
    assert sent[0]["body"] == "Atrasada desde 25/10"
    assert [a["action"] for a in sent[0]["actions"]] == ["done", "snooze1h"]


def test_hourly_limit_folds_into_summary(services, engine):
    eng, sender = engine
    only_tasks(services, set())
    for i in range(8):
        services.tasks.create(f"Tarefa {i}", actor="t", when="2026-10-25 15:00")
    sent = eng.run(at(DAY, 15, 0))
    assert len(sent) == 6  # max_por_hora: 6 -> 5 single pushes + 1 summary
    assert sent[-1]["title"] == "3 lembretes pendentes" and sent[-1]["url"] == "/tarefas/lembretes"
    assert eng.run(at(DAY, 15, 1)) == []  # budget used up this hour


def test_waiting_task_follow_up_on_fifth_day(services, engine):
    eng, sender = engine
    only_tasks(services, {"m4rc3nar"})  # aguardando since 2026-12-08, cobrar_em 5 dias, 09:30
    assert eng.run(at(dt.date(2026, 12, 13), 9, 29)) == []
    sent = eng.run(at(dt.date(2026, 12, 13), 9, 30))
    assert sent[0]["body"] == "Aguardando resposta da marcenaria há 5 dias"
    assert [a["action"] for a in sent[0]["actions"]] == ["resume", "still_waiting"]


def test_completing_or_snoozing_resolves_occurrence(services, engine):
    eng, sender = engine
    only_tasks(services, set())
    now = services.tasks.now()
    r = services.tasks.create(
        "Ligar",
        actor="t",
        when=(now - dt.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M"),
        ignore_silence=True,
    )
    real_now = now.replace(tzinfo=TZ)
    assert len(eng.run(real_now)) == 1
    services.tasks.snooze_for(r.task_id, "1 hora", actor="t")
    occ = services.db.query_one(
        "SELECT resolution FROM reminder_occurrences WHERE task_id = ?", (r.task_id,)
    )
    assert occ["resolution"] == "adiada"
    assert eng.run(real_now + dt.timedelta(minutes=1)) == []
    assert len(eng.run(real_now + dt.timedelta(minutes=61))) == 1


def test_task_created_by_ai_fires_in_five_minutes(services, engine):
    eng, sender = engine
    only_tasks(services, set())
    now = services.tasks.now()
    when = (now + dt.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M")
    r = services.tasks.create("Beber água", actor="Claude", when=when, ignore_silence=True)
    base = now.replace(tzinfo=TZ)
    assert eng.run(base + dt.timedelta(minutes=4)) == []
    sent = eng.run(base + dt.timedelta(minutes=5))
    assert sent[0]["tag"] == r.task_id and sent[0]["body"].startswith("Hoje às")


def test_no_devices_sends_nothing(services):
    class NoDevices(FakeSender):
        def has_devices(self):
            return False

    eng = ReminderEngine(services.db, services.runtime, NoDevices(), services.checkins)
    assert eng.run(at(DAY, 9)) == []
    assert services.db.query_one("SELECT COUNT(*) AS n FROM reminder_occurrences")["n"] == 0
