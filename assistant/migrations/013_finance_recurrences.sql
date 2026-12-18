-- Index (from Recorrências/): what comes back every month or year, as the owner decided.
-- The notes are read again on startup.
CREATE TABLE finance_recurrences (
    path TEXT PRIMARY KEY,
    id TEXT NOT NULL,
    data TEXT NOT NULL           -- JSON, checked when indexed
);
