-- 005_outbox_and_global_audit.sql
-- SOLO ARCHIVO DE MIGRACIÓN (no ejecutar contra bases reales ni producción sin pre-chequeo).
-- No altera migrations/001*, 002* ni 003*.

-- 1. Evento lógico único (1 evento payment.verified por pago confirmado)
CREATE TABLE IF NOT EXISTS outbox_events (
    event_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    aggregate_type TEXT NOT NULL, -- ej. 'PAYMENT_REQUEST'
    aggregate_id TEXT NOT NULL,   -- ej. payment_request.id
    event_type TEXT NOT NULL,     -- ej. 'payment.verified'
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_outbox_events_tenant_event UNIQUE (tenant_id, event_id),
    CONSTRAINT uq_outbox_logical_event UNIQUE (tenant_id, aggregate_type, aggregate_id, event_type)
);

CREATE INDEX IF NOT EXISTS idx_outbox_events_tenant_created
    ON outbox_events (tenant_id, created_at DESC);

-- 2. Extensión Transactional Outbox y Fencing Token en webhook_deliveries
-- En el patrón outbox, una entrega recién encolada (PENDING) inicia con attempt = 0
-- y claim_outbox_deliveries incrementa a attempt = 1 al tomar el primer intento real.
ALTER TABLE webhook_deliveries
    DROP CONSTRAINT IF EXISTS webhook_deliveries_attempt_check;

ALTER TABLE webhook_deliveries
    ADD CONSTRAINT webhook_deliveries_attempt_check CHECK (attempt >= 0);

ALTER TABLE webhook_deliveries
    ADD COLUMN IF NOT EXISTS tenant_id TEXT,
    ADD COLUMN IF NOT EXISTS http_status INTEGER,
    ADD COLUMN IF NOT EXISTS signature TEXT,
    ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ADD COLUMN IF NOT EXISTS locked_by TEXT,
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_error TEXT,
    ADD COLUMN IF NOT EXISTS fencing_token BIGINT NOT NULL DEFAULT 0 CHECK (fencing_token >= 0);

-- Pre-chequeo y backfill manual de tenant_id desde webhook_endpoints antes de SET NOT NULL:
-- UPDATE webhook_deliveries d
-- SET tenant_id = e.tenant_id
-- FROM webhook_endpoints e
-- WHERE d.endpoint_id = e.id AND d.tenant_id IS NULL;
-- SELECT COUNT(*) FROM webhook_deliveries WHERE tenant_id IS NULL; -- debe ser 0
-- ALTER TABLE webhook_deliveries ALTER COLUMN tenant_id SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'fk_webhook_deliveries_outbox_tenant'
    ) THEN
        ALTER TABLE webhook_deliveries
            ADD CONSTRAINT fk_webhook_deliveries_outbox_tenant
            FOREIGN KEY (tenant_id, event_id)
            REFERENCES outbox_events (tenant_id, event_id)
            ON DELETE RESTRICT NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'fk_webhook_deliveries_endpoint_tenant'
    ) THEN
        ALTER TABLE webhook_deliveries
            ADD CONSTRAINT fk_webhook_deliveries_endpoint_tenant
            FOREIGN KEY (tenant_id, endpoint_id)
            REFERENCES webhook_endpoints (tenant_id, id)
            ON DELETE RESTRICT NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'uq_webhook_delivery_event_endpoint'
    ) THEN
        -- 1 fila de trabajo por (evento lógico, endpoint); previene entregas duplicadas.
        ALTER TABLE webhook_deliveries
            ADD CONSTRAINT uq_webhook_delivery_event_endpoint
            UNIQUE (event_id, endpoint_id);
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS idx_webhook_outbox_claim
    ON webhook_deliveries (status, next_attempt_at, lease_expires_at)
    WHERE status IN ('PENDING', 'RETRYABLE');

-- 3. Auditoría financiera global append-only
-- Acciones esperadas:
--   payment_request.created, payment.verified, reconciliation.discrepancy_detected,
--   webhook_endpoint.secret_rotated, webhook.stale_fencing_token,
--   api_key.created, api_key.revoked, permission.changed, config.updated
CREATE TABLE IF NOT EXISTS audit_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id TEXT REFERENCES tenants(id) ON DELETE RESTRICT,
    actor_type TEXT NOT NULL CHECK (actor_type IN ('API_KEY', 'USER', 'WORKER', 'SYSTEM')),
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    request_id TEXT,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_events_tenant_created
    ON audit_events (tenant_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_audit_events_resource
    ON audit_events (resource_type, resource_id, created_at DESC);

CREATE OR REPLACE FUNCTION prevent_audit_events_mutation()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only (% not allowed)', TG_OP;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_audit_events_append_only ON audit_events;
CREATE TRIGGER trg_audit_events_append_only
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW
    EXECUTE FUNCTION prevent_audit_events_mutation();

-- 4. Propiedad blindada (rielx_owner) y privilegios mínimos para rol de aplicación (rielx_app)
-- NOTA: Ejecutar como superusuario/migrador en entornos donde existan los roles rielx_owner y rielx_app.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rielx_owner') THEN
        ALTER TABLE audit_events OWNER TO rielx_owner;
        ALTER FUNCTION prevent_audit_events_mutation() OWNER TO rielx_owner;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rielx_app') THEN
        REVOKE ALL ON TABLE audit_events FROM PUBLIC, rielx_app;
        GRANT SELECT, INSERT ON TABLE audit_events TO rielx_app;
        GRANT USAGE, SELECT ON SEQUENCE audit_events_id_seq TO rielx_app;
        -- Sin ALTER, DROP, TRIGGER, UPDATE, DELETE ni TRUNCATE sobre audit_events.
    END IF;
END
$$;

INSERT INTO schema_migrations (version)
VALUES ('005_outbox_and_global_audit')
ON CONFLICT (version) DO NOTHING;
