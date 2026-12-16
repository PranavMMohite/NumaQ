-- NumaQ :: PostgreSQL schema
-- Double-entry invariant: every SETTLED payment has exactly one DEBIT and one CREDIT.

CREATE TABLE IF NOT EXISTS accounts (
    account_id   VARCHAR(64) PRIMARY KEY,
    vpa          VARCHAR(128) NOT NULL UNIQUE,
    balance_inr  NUMERIC(16, 2) NOT NULL DEFAULT 100000.00,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS transactions (
    tx_id             VARCHAR(64) PRIMARY KEY,
    idempotency_key   VARCHAR(160) NOT NULL UNIQUE,
    sender_vpa        VARCHAR(128) NOT NULL,
    receiver_vpa      VARCHAR(128) NOT NULL,
    amount_inr        NUMERIC(16, 2) NOT NULL,
    city_code         VARCHAR(32) NOT NULL,
    is_new_device     BOOLEAN NOT NULL DEFAULT FALSE,
    status            VARCHAR(16) NOT NULL
                      CHECK (status IN ('SETTLED', 'HELD', 'BLOCKED', 'DLQ')),
    fraud_prob        DOUBLE PRECISION,
    expected_loss_inr NUMERIC(16, 2),
    inference_ms      DOUBLE PRECISION,
    zscore            DOUBLE PRECISION,
    top_reasons       JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    entry_id    VARCHAR(64) PRIMARY KEY,
    tx_id       VARCHAR(64) NOT NULL REFERENCES transactions(tx_id) ON DELETE RESTRICT,
    account_vpa VARCHAR(128) NOT NULL,
    entry_type  VARCHAR(8) NOT NULL CHECK (entry_type IN ('DEBIT', 'CREDIT')),
    amount_inr  NUMERIC(16, 2) NOT NULL CHECK (amount_inr > 0),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_transactions_created_at
    ON transactions (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_transactions_status
    ON transactions (status);
CREATE INDEX IF NOT EXISTS idx_ledger_tx_id
    ON ledger_entries (tx_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_tx_entry
    ON ledger_entries (tx_id, entry_type);
CREATE INDEX IF NOT EXISTS idx_ledger_created_at
    ON ledger_entries (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ledger_account_vpa
    ON ledger_entries (account_vpa);
