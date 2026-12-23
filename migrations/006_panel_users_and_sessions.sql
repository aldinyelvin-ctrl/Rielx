-- 006_panel_users_and_sessions.sql
-- SOLO ARCHIVO DE MIGRACIÓN (no altera migrations/001*..005*).
-- Usuarios humanos y sesiones opacas (token SHA-256) para /panel/api/*.

CREATE TABLE IF NOT EXISTS panel_users (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    email TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('OWNER', 'ADMIN', 'FINANCE', 'DEVELOPER', 'VIEWER')),
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'DISABLED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_login_at TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_panel_users_email_lower
    ON panel_users (LOWER(email));

CREATE TABLE IF NOT EXISTS panel_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES panel_users(id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    csrf_token TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_panel_sessions_user_active
    ON panel_sessions (user_id)
    WHERE revoked_at IS NULL;

INSERT INTO schema_migrations (version)
VALUES ('006_panel_users_and_sessions')
ON CONFLICT (version) DO NOTHING;
