-- Index: planning of tasks (derived from `categoria`, `prazo` and `planejamentos`).
-- `tasks.due_at` stays the next reminder: deadlines and plans never feed it.
-- An app from before this migration ignores these and can run on the same database.
ALTER TABLE tasks ADD COLUMN category TEXT NOT NULL DEFAULT 'geral';
ALTER TABLE tasks ADD COLUMN deadline TEXT;        -- AAAA-MM-DD
ALTER TABLE tasks ADD COLUMN invalid_fields TEXT;  -- planning fields that can't be read

CREATE TABLE task_plans (
    path TEXT NOT NULL,
    id TEXT,                 -- NULL until the app writes one
    day TEXT NOT NULL,       -- AAAA-MM-DD
    status TEXT NOT NULL     -- planejado | concluido | cancelado | trabalhado
);
CREATE INDEX task_plans_path ON task_plans(path);
CREATE INDEX task_plans_day ON task_plans(day, status);
