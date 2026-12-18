-- Index (from Dados/Faturas): what the bank says was paid and charged on each bill, and
-- a difference the owner accepted. The files are read again on startup.
ALTER TABLE finance_bills ADD COLUMN payments TEXT;  -- JSON [{data, valor, ...}]
ALTER TABLE finance_bills ADD COLUMN charges TEXT;   -- JSON [{tipo, valor, info}]
ALTER TABLE finance_bills ADD COLUMN accepted TEXT;  -- JSON {difference, note, by, at}
