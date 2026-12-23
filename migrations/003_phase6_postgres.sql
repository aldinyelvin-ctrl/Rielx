-- Phase 6 PostgreSQL schema: webhooks, conciliación de solo lectura y reportes
-- Solo archivo de diseño/migración; no altera CORE-003 ni Enterprise V1.

CREATE TABLE IF NOT EXISTS webhook_endpoints (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    url TEXT NOT NULL,
    active_secret TEXT NOT NULL,
    previous_secret TEXT,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_webhook_endpoints_tenant
    ON webhook_endpoints (tenant_id);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    endpoint_id TEXT NOT NULL REFERENCES webhook_endpoints(id) ON DELETE RESTRICT,
    event_type TEXT NOT NULL,
    payload JSONB NOT NULL,
    attempt INTEGER NOT NULL CHECK (attempt >= 1),
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'DELIVERED', 'RETRYABLE', 'FAILED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_event
    ON webhook_deliveries (event_id, attempt);

CREATE TABLE IF NOT EXISTS reconciliation_runs (
    run_id TEXT PRIMARY KEY,
    checked_payments INTEGER NOT NULL CHECK (checked_payments >= 0),
    checked_requests INTEGER NOT NULL CHECK (checked_requests >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS reconciliation_discrepancies (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES reconciliation_runs(run_id) ON DELETE RESTRICT,
    type TEXT NOT NULL,
    description TEXT NOT NULL,
    related_payment_id TEXT,
    related_request_id TEXT,
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'UNDER_REVIEW', 'RESOLVED', 'REJECTED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_reconciliation_discrepancies_status
    ON reconciliation_discrepancies (status, created_at DESC);

CREATE TABLE IF NOT EXISTS report_metadata (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    format TEXT NOT NULL CHECK (format IN ('JSON', 'CSV', 'TXT', 'PDF')),
    total_records INTEGER NOT NULL CHECK (total_records >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    retain_until TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '12 months')
);
