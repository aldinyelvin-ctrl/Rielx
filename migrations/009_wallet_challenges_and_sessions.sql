-- 009_wallet_challenges_and_sessions.sql
-- SOLO ARCHIVO DE MIGRACIÓN (aditiva e idempotente).
-- Persistencia multi-proceso de desafíos anti-replay y sesiones de wallet no custodiales.
-- NUNCA almacena claves privadas ni seeds.

CREATE TABLE IF NOT EXISTS wallet_challenges (
    challenge_id TEXT PRIMARY KEY,
    nonce TEXT NOT NULL UNIQUE,
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    address TEXT NOT NULL,
    network TEXT NOT NULL CHECK (network IN ('XRPL', 'STELLAR', 'SOLANA', 'ETHEREUM')),
    message TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_wallet_challenges_tenant_active
    ON wallet_challenges (tenant_id, expires_at)
    WHERE used_at IS NULL;

CREATE TABLE IF NOT EXISTS wallet_sessions (
    session_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    provider TEXT NOT NULL,
    address TEXT NOT NULL,
    network TEXT NOT NULL CHECK (network IN ('XRPL', 'STELLAR', 'SOLANA', 'ETHEREUM')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_wallet_sessions_tenant_active
    ON wallet_sessions (tenant_id, address, network)
    WHERE revoked_at IS NULL;

INSERT INTO schema_migrations (version)
VALUES ('009_wallet_challenges_and_sessions')
ON CONFLICT (version) DO NOTHING;
