-- CORE-003 PostgreSQL schema for Rielx (rielx_development)

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS consumed_payments (
    tx_hash TEXT PRIMARY KEY,
    consumed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS payment_deliveries (
    tx_hash TEXT PRIMARY KEY REFERENCES consumed_payments(tx_hash) ON DELETE RESTRICT,
    request_id TEXT NOT NULL UNIQUE,
    resource_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'PROCESSING', 'DELIVERED', 'RETRYABLE', 'FAILED')),
    response_json JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    delivered_at TIMESTAMPTZ,
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    fencing_token BIGINT NOT NULL DEFAULT 0 CHECK (fencing_token >= 0),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    CONSTRAINT chk_processing_lease_coherent CHECK (
        status <> 'PROCESSING' OR (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_payment_deliveries_claim
    ON payment_deliveries (status, lease_expires_at);

CREATE TABLE IF NOT EXISTS payment_delivery_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tx_hash TEXT NOT NULL REFERENCES payment_deliveries(tx_hash) ON DELETE RESTRICT,
    event_type TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'PROCESSING', 'DELIVERED', 'RETRYABLE', 'FAILED')),
    worker_id TEXT,
    fencing_token BIGINT,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_payment_delivery_events_tx_hash
    ON payment_delivery_events (tx_hash, id);

CREATE OR REPLACE FUNCTION prevent_payment_delivery_events_mutation()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'payment_delivery_events is append-only (% not allowed)', TG_OP;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_payment_delivery_events_append_only ON payment_delivery_events;
CREATE TRIGGER trg_payment_delivery_events_append_only
    BEFORE UPDATE OR DELETE ON payment_delivery_events
    FOR EACH ROW
    EXECUTE FUNCTION prevent_payment_delivery_events_mutation();

INSERT INTO schema_migrations (version)
VALUES ('001_core003_postgres')
ON CONFLICT (version) DO NOTHING;
