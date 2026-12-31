-- Index: progress inside a task (derived from `## Checklist`, worked days and waiting-for).
-- `tasks.follow_up` now holds a duration, a day (AAAA-MM-DD) or 'não'.
-- An app from before this migration ignores these and can run on the same database.
ALTER TABLE tasks ADD COLUMN checklist_done INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN checklist_total INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN waiting_for TEXT;
ALTER TABLE task_plans ADD COLUMN minutes INTEGER;  -- worked on that day, when it was said
