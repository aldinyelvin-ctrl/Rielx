-- 004_tenants_api_keys_and_verifications.sql
-- SOLO ARCHIVO DE MIGRACIÓN (no ejecutar contra bases reales ni producción sin pre-chequeo).
-- No altera migrations/001*, 002* ni 003*.

CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    environment TEXT NOT NULL CHECK (environment IN ('development', 'sandbox', 'production')),
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'SUSPENDED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS api_keys (
    key_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    key_prefix TEXT NOT NULL,
    -- Cifrado reversible autenticado (AES-256-GCM / envelope encryption o referencia KMS).
    -- NO almacenar hash unidireccional: HMAC-SHA256 requiere recalcular la firma.
    secret_ciphertext TEXT NOT NULL,
    key_version TEXT NOT NULL DEFAULT 'v1',
    role TEXT NOT NULL CHECK (role IN ('OWNER', 'ADMIN', 'FINANCE', 'DEVELOPER', 'VIEWER')),
    revoked_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_api_keys_tenant_active
    ON api_keys (tenant_id)
    WHERE revoked_at IS NULL;

-- =========================================================================
-- PRE-CHEQUEOS OBLIGATORIOS ANTES DE VALIDAR RESTRICCIONES EN TABLAS CON DATOS
-- NO asumir 'development' automáticamente para filas históricas.
-- Confirmar manualmente el entorno real de cada tenant_id huérfano antes de insertar en `tenants`.
--
-- 1) Estados existentes en payment_requests:
--    SELECT DISTINCT status FROM payment_requests;
-- 2) Duplicados de end_to_end_id por tenant (end_to_end_id ya es TEXT NOT NULL en 002):
--    SELECT tenant_id, end_to_end_id, COUNT(*)
--    FROM payment_requests GROUP BY 1, 2 HAVING COUNT(*) > 1;
-- 3) Tenants ambiguos/huérfanos en payment_requests (confirmar environment real manualmente):
--    SELECT DISTINCT pr.tenant_id
--    FROM payment_requests pr
--    LEFT JOIN tenants t ON t.id = pr.tenant_id
--    WHERE t.id IS NULL;
-- 4) Confirmar 0 filas NULL en tenant_id antes de SET NOT NULL en Fase 6:
--    SELECT COUNT(*) FROM reconciliation_runs WHERE tenant_id IS NULL;
--    SELECT COUNT(*) FROM reconciliation_discrepancies WHERE tenant_id IS NULL;
--    SELECT COUNT(*) FROM report_metadata WHERE tenant_id IS NULL;
-- =========================================================================

ALTER TABLE payment_requests
    DROP CONSTRAINT IF EXISTS payment_requests_status_check;

ALTER TABLE payment_requests
    ADD CONSTRAINT payment_requests_status_check CHECK (
        status IN (
            'PENDING',
            'PENDING_VERIFICATION',
            'VERIFICATION_REVIEW',
            'CONFIRMED',
            'VERIFIED',
            'PARTIAL',
            'OVERPAID',
            'EXPIRED',
            'CANCELLED'
        )
    ) NOT VALID;

ALTER TABLE payment_requests VALIDATE CONSTRAINT payment_requests_status_check;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'uq_payment_requests_tenant_id'
    ) THEN
        ALTER TABLE payment_requests
            ADD CONSTRAINT uq_payment_requests_tenant_id UNIQUE (tenant_id, id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'uq_payment_requests_tenant_e2e'
    ) THEN
        ALTER TABLE payment_requests
            ADD CONSTRAINT uq_payment_requests_tenant_e2e UNIQUE (tenant_id, end_to_end_id);
    END IF;
END
$$;

-- Agregar FK compuesta/parent después de confirmar 0 filas huérfanas con el pre-chequeo 3.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'fk_payment_requests_tenant'
    ) THEN
        ALTER TABLE payment_requests
            ADD CONSTRAINT fk_payment_requests_tenant
            FOREIGN KEY (tenant_id) REFERENCES tenants(id) ON DELETE RESTRICT NOT VALID;
    END IF;
END
$$;

-- VALIDATE CONSTRAINT se ejecuta tras confirmar el backfill manual con el entorno real:
-- ALTER TABLE payment_requests VALIDATE CONSTRAINT fk_payment_requests_tenant;

-- Historial append-only de intentos de verificación (nunca UPDATE que sobrescriba evidencia).
CREATE TABLE IF NOT EXISTS payment_verifications (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    payment_request_id TEXT NOT NULL,
    network TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    tx_hash TEXT NOT NULL,
    verification_status TEXT NOT NULL CHECK (
        verification_status IN ('VERIFIED', 'PENDING', 'FAILED', 'DISCREPANCY')
    ),
    delivered_amount TEXT,
    verification_evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    verified_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT fk_payment_verifications_request_tenant
        FOREIGN KEY (tenant_id, payment_request_id)
        REFERENCES payment_requests (tenant_id, id)
        ON DELETE RESTRICT
);

-- Anti-reutilización: un tx_hash solo puede estar VERIFIED una vez por red.
-- Intentos FAILED/DISCREPANCY/PENDING no bloquean una verificación posterior legítima.
CREATE UNIQUE INDEX IF NOT EXISTS uq_verified_tx_per_network
    ON payment_verifications (network, tx_hash)
    WHERE verification_status = 'VERIFIED';

CREATE INDEX IF NOT EXISTS idx_payment_verifications_request
    ON payment_verifications (tenant_id, payment_request_id, created_at DESC);

-- Extensiones incrementales Fase 6 (tenant_id nullable inicialmente para tablas legacy).
ALTER TABLE webhook_endpoints
    ADD COLUMN IF NOT EXISTS events JSONB NOT NULL DEFAULT '["payment.verified"]'::jsonb;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'uq_webhook_endpoints_tenant_id'
    ) THEN
        ALTER TABLE webhook_endpoints
            ADD CONSTRAINT uq_webhook_endpoints_tenant_id UNIQUE (tenant_id, id);
    END IF;
END
$$;

ALTER TABLE reconciliation_runs
    ADD COLUMN IF NOT EXISTS tenant_id TEXT;

ALTER TABLE reconciliation_discrepancies
    ADD COLUMN IF NOT EXISTS tenant_id TEXT;

ALTER TABLE report_metadata
    ADD COLUMN IF NOT EXISTS tenant_id TEXT;

-- Tras backfill manual verificado (0 filas NULL), ejecutar:
-- ALTER TABLE reconciliation_runs ALTER COLUMN tenant_id SET NOT NULL;
-- ALTER TABLE reconciliation_discrepancies ALTER COLUMN tenant_id SET NOT NULL;
-- ALTER TABLE report_metadata ALTER COLUMN tenant_id SET NOT NULL;
-- ALTER TABLE reconciliation_runs VALIDATE CONSTRAINT uq_reconciliation_runs_tenant_run;
-- ALTER TABLE reconciliation_discrepancies VALIDATE CONSTRAINT fk_reconciliation_discrepancies_run_tenant;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'uq_reconciliation_runs_tenant_run'
    ) THEN
        ALTER TABLE reconciliation_runs
            ADD CONSTRAINT uq_reconciliation_runs_tenant_run UNIQUE (tenant_id, run_id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'fk_reconciliation_discrepancies_run_tenant'
    ) THEN
        ALTER TABLE reconciliation_discrepancies
            ADD CONSTRAINT fk_reconciliation_discrepancies_run_tenant
            FOREIGN KEY (tenant_id, run_id)
            REFERENCES reconciliation_runs (tenant_id, run_id)
            ON DELETE RESTRICT NOT VALID;
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS idx_reconciliation_discrepancies_tenant_created
    ON reconciliation_discrepancies (tenant_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_report_metadata_tenant_created
    ON report_metadata (tenant_id, created_at DESC);

-- Permisos recomendados (rol aplicación sin UPDATE/DELETE en payment_verifications):
-- GRANT SELECT, INSERT ON TABLE payment_verifications TO rielx_app;

INSERT INTO schema_migrations (version)
VALUES ('004_tenants_api_keys_and_verifications')
ON CONFLICT (version) DO NOTHING;
