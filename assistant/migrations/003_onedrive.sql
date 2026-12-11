-- OneDrive storage state and Microsoft sign-in. Machine state only: losing it
-- means signing in again and re-downloading the vault, never losing notes.

ALTER TABLE sync_state ADD COLUMN vault_path TEXT;

-- Every item under the vault folder, as OneDrive reports it. Paths are derived
-- from (name, parent_id), because delta responses do not carry full paths.
CREATE TABLE drive_items (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    parent_id TEXT,
    is_folder INTEGER NOT NULL DEFAULT 0,
    etag TEXT,
    ctag TEXT,
    size INTEGER,
    modified_at TEXT,
    path TEXT,              -- vault-relative; NULL when not under the vault (or hidden)
    mirror_ctag TEXT        -- cTag of the content cached in the local mirror
);
CREATE INDEX drive_items_path ON drive_items(path);
CREATE INDEX drive_items_parent ON drive_items(parent_id);

-- What the indexer has acknowledged, so changes are re-delivered if indexing fails.
CREATE TABLE drive_emitted (
    path TEXT PRIMARY KEY,
    etag TEXT NOT NULL
);

-- msal token cache of the account that owns the OneDrive, encrypted with Fernet.
CREATE TABLE oauth_tokens (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    owner_email TEXT NOT NULL,
    cache_encrypted BLOB NOT NULL,
    updated_at TEXT NOT NULL
);

-- Pending authorization-code flows (state, PKCE verifier), kept a few minutes.
CREATE TABLE oauth_flows (
    state TEXT PRIMARY KEY,
    flow_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
