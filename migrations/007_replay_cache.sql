-- 007_replay_cache.sql
-- SOLO ARCHIVO DE MIGRACIÓN (no altera migrations/001*..006*).
-- Almacén anti-replay durable compartido entre procesos/workers HMAC v2.

CREATE TABLE IF NOT EXISTS hmac_replay_cache (
    key_hash TEXT PRIMARY KEY,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_hmac_replay_cache_expires_at
    ON hmac_replay_cache (expires_at);

INSERT INTO schema_migrations (version)
VALUES ('007_replay_cache')
ON CONFLICT (version) DO NOTHING;
