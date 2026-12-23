-- Enterprise V1 PostgreSQL schema (payment_requests e idempotency_keys)
-- Solo archivo de diseño/migración; no altera CORE-003.

CREATE TABLE IF NOT EXISTS payment_requests (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    network TEXT NOT NULL,
    symbol TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    amount TEXT NOT NULL,
    internal_reference TEXT NOT NULL,
    commercial_reference TEXT,
    end_to_end_id TEXT NOT NULL,
    return_url TEXT,
    status TEXT NOT NULL CHECK (
        status IN (
            'PENDING',
            'PENDING_VERIFICATION',
            'VERIFICATION_REVIEW',
            'CONFIRMED',
            'PARTIAL',
            'OVERPAID',
            'EXPIRED',
            'CANCELLED'
        )
    ),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_payment_requests_tenant_created
    ON payment_requests (tenant_id, created_at DESC);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    retain_until TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '12 months'),
    PRIMARY KEY (tenant_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_idempotency_keys_retain_until
    ON idempotency_keys (retain_until);
