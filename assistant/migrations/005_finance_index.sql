-- Index: finance (derived from <pastas.financas>; rebuilt by reindex)
CREATE TABLE finance_accounts (
    path TEXT PRIMARY KEY,
    id TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,          -- corrente | cartao | poupanca | investimento | dinheiro
    space TEXT NOT NULL,
    closing_day INTEGER,
    due_day INTEGER,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE finance_categories (
    path TEXT NOT NULL,
    id TEXT NOT NULL,
    label TEXT NOT NULL,
    grp TEXT NOT NULL,
    nature TEXT NOT NULL,        -- despesa | receita | divida | movimentacao
    essential INTEGER NOT NULL DEFAULT 0,
    position INTEGER NOT NULL,
    PRIMARY KEY (path, id)
);

CREATE TABLE finance_transactions (
    path TEXT NOT NULL,
    id TEXT NOT NULL,
    account TEXT NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT,
    batch TEXT,
    date TEXT NOT NULL,          -- AAAA-MM-DD
    competence TEXT NOT NULL,    -- AAAA-MM
    cash_date TEXT,
    cents INTEGER NOT NULL,      -- negative = outflow, in every account type
    description TEXT NOT NULL,
    category TEXT,
    state TEXT NOT NULL,         -- pendente | sugerida | duvida | confirmada
    bank_status TEXT,
    space TEXT NOT NULL,
    parent TEXT,                 -- parte_de (splits)
    version TEXT NOT NULL,
    data TEXT NOT NULL,          -- every cell, as JSON
    PRIMARY KEY (path, id)
);
CREATE INDEX finance_transactions_id ON finance_transactions(id);
CREATE INDEX finance_transactions_month ON finance_transactions(competence, date);
CREATE INDEX finance_transactions_account ON finance_transactions(account, date);
CREATE INDEX finance_transactions_state ON finance_transactions(state, date);
CREATE INDEX finance_transactions_parent ON finance_transactions(parent);

CREATE TABLE finance_balances (
    path TEXT NOT NULL,
    id TEXT NOT NULL,
    account TEXT NOT NULL,
    date TEXT NOT NULL,
    cents INTEGER NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (path, id)
);

CREATE TABLE finance_bills (
    path TEXT NOT NULL,
    id TEXT NOT NULL,
    account TEXT NOT NULL,
    external_id TEXT,
    due TEXT NOT NULL,
    closing TEXT,
    cents INTEGER NOT NULL,      -- positive = owed
    PRIMARY KEY (path, id)
);

-- Which bank account feeds which account. Written only after the owner confirms.
CREATE TABLE finance_sources (
    path TEXT NOT NULL,
    id TEXT NOT NULL,            -- the provider's account id
    account TEXT NOT NULL,
    item TEXT NOT NULL,
    since TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (path, id)
);
