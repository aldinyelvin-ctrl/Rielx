-- 008_secret_encryption_metadata.sql
-- SOLO ARCHIVO DE MIGRACIÓN (expand-only, aditiva e idempotente).
-- No altera ni elimina columnas legacy; no rompe entregas webhook en vuelo.
-- No altera migrations/001*..007*.

-- 1. Metadatos de cifrado reversible en api_keys (conserva secret_ciphertext y key_version)
ALTER TABLE api_keys
    ADD COLUMN IF NOT EXISTS secret_nonce TEXT,
    ADD COLUMN IF NOT EXISTS encryption_alg TEXT NOT NULL DEFAULT 'AES-256-GCM',
    ADD COLUMN IF NOT EXISTS kms_key_ref TEXT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'chk_api_keys_encryption_alg'
    ) THEN
        ALTER TABLE api_keys
            ADD CONSTRAINT chk_api_keys_encryption_alg
            CHECK (encryption_alg IN ('LEGACY_PLAIN', 'AES-256-GCM', 'KMS_ENVELOPE'));
    END IF;
END
$$;

-- 2. Columnas aditivas de cifrado en webhook_endpoints (conserva active_secret y previous_secret legacy)
ALTER TABLE webhook_endpoints
    ADD COLUMN IF NOT EXISTS active_secret_ciphertext TEXT,
    ADD COLUMN IF NOT EXISTS active_secret_nonce TEXT,
    ADD COLUMN IF NOT EXISTS previous_secret_ciphertext TEXT,
    ADD COLUMN IF NOT EXISTS previous_secret_nonce TEXT,
    ADD COLUMN IF NOT EXISTS secret_key_version TEXT NOT NULL DEFAULT 'v1',
    ADD COLUMN IF NOT EXISTS encryption_alg TEXT NOT NULL DEFAULT 'LEGACY_PLAIN',
    ADD COLUMN IF NOT EXISTS kms_key_ref TEXT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'chk_webhook_endpoints_encryption_alg'
    ) THEN
        ALTER TABLE webhook_endpoints
            ADD CONSTRAINT chk_webhook_endpoints_encryption_alg
            CHECK (encryption_alg IN ('LEGACY_PLAIN', 'AES-256-GCM', 'KMS_ENVELOPE'));
    END IF;
END
$$;

-- 3. Trazabilidad de versión de llave en webhook_deliveries (nullable para entregas en vuelo)
ALTER TABLE webhook_deliveries
    ADD COLUMN IF NOT EXISTS secret_key_version TEXT DEFAULT 'v1';

CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_key_version
    ON webhook_deliveries (secret_key_version)
    WHERE status IN ('PENDING', 'RETRYABLE');

INSERT INTO schema_migrations (version)
VALUES ('008_secret_encryption_metadata')
ON CONFLICT (version) DO NOTHING;
