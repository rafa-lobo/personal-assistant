-- Index: tasks (derived from files with `tipo: tarefa`)
CREATE TABLE tasks (
    path TEXT PRIMARY KEY,
    id TEXT UNIQUE,              -- NULL until the app writes one (missing or duplicated id)
    title TEXT NOT NULL,
    status TEXT NOT NULL,        -- aberta | aguardando | feita | cancelada
    mode TEXT NOT NULL,          -- unica | recorrente
    when_value TEXT,             -- AAAA-MM-DD or AAAA-MM-DD HH:MM
    remind_at TEXT,              -- HH:MM
    repeat TEXT,                 -- RRULE
    interval_after_done TEXT,    -- duration
    nag_every TEXT,              -- duration or 'não'
    nag_max INTEGER,
    waiting_since TEXT,
    follow_up TEXT,              -- duration
    last_done TEXT,
    area TEXT,
    project TEXT,
    form TEXT,                   -- check-in kind for routines
    ignore_silence INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    created_by TEXT,
    due_at TEXT                  -- next due moment, local 'AAAA-MM-DD HH:MM' (NULL = no reminder)
);
CREATE INDEX tasks_status ON tasks(status);

-- Machine state

CREATE TABLE push_subscriptions (
    endpoint TEXT PRIMARY KEY,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    device TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE reminder_occurrences (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL,
    due_at TEXT NOT NULL,        -- local 'AAAA-MM-DD HH:MM'
    attempts INTEGER NOT NULL DEFAULT 0,
    last_sent_at TEXT,           -- UTC ISO
    resolution TEXT,             -- feita | adiada | sem_resposta | alterada
    resolved_at TEXT,
    UNIQUE (task_id, due_at)
);
CREATE INDEX occurrences_open ON reminder_occurrences(task_id) WHERE resolution IS NULL;

CREATE TABLE notifications (
    id INTEGER PRIMARY KEY,
    task_id TEXT,                -- NULL for the "N lembretes pendentes" summary and tests
    occurrence_id INTEGER,
    sent_at TEXT NOT NULL,       -- UTC ISO
    result TEXT NOT NULL,        -- ok | sem_aparelho | erro: ...
    action TEXT,                 -- action taken from the notification
    action_at TEXT
);
CREATE INDEX notifications_sent ON notifications(sent_at);
