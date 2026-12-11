-- Index tables (derived from vault files; can be dropped and rebuilt by `reindex`)

CREATE TABLE files (
    path TEXT PRIMARY KEY,
    item_id TEXT,
    version TEXT NOT NULL,
    content_hash TEXT,
    is_text INTEGER NOT NULL,
    size INTEGER NOT NULL,
    modified_at TEXT,
    type TEXT,
    title TEXT,
    frontmatter TEXT
);
CREATE INDEX files_type ON files(type);

CREATE VIRTUAL TABLE notes_fts USING fts5(
    path UNINDEXED,
    title,
    body,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE checkins (
    date TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    mode TEXT,
    workday INTEGER,
    statuses TEXT NOT NULL,      -- JSON {kind: aguardando|completo}
    fields TEXT NOT NULL
);

CREATE TABLE problems (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,          -- validacao | conflito | leitura
    message TEXT NOT NULL,
    detected_at TEXT NOT NULL
);
CREATE INDEX problems_path ON problems(path);

-- Machine state (not derived)

CREATE TABLE users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    name TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    expires_at TEXT NOT NULL,
    user_agent TEXT
);

CREATE TABLE sync_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    drive_id TEXT,
    vault_item_id TEXT,
    delta_link TEXT,
    last_sync TEXT,
    last_error TEXT
);

CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    path TEXT,
    summary TEXT
);
