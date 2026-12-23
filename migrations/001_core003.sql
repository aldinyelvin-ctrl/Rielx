-- CORE-003 se aplica oficialmente mediante migrations.core003_runner.
-- SQLite no puede impedir que un consumidor que controla su propia conexión
-- ejecute este recurso. Por ello el archivo es transaccional también fuera
-- del runner, aunque no ofrece sus diagnósticos ni validación previa.
PRAGMA foreign_keys = ON;
BEGIN IMMEDIATE;

CREATE TABLE payment_deliveries_new (
    tx_hash TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    resource_id TEXT NOT NULL,

    status TEXT NOT NULL CHECK (
        status IN (
            'PENDING',
            'PROCESSING',
            'DELIVERED',
            'RETRYABLE',
            'FAILED'
        )
    ),

    response_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    delivered_at TEXT,

    lease_owner TEXT,
    lease_expires_at INTEGER,

    fencing_token INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(fencing_token) = 'integer' AND fencing_token >= 0),

    attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(attempt_count) = 'integer' AND attempt_count >= 0),

    updated_at INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(updated_at) = 'integer' AND updated_at >= 0),

    CHECK (
        typeof(tx_hash) = 'text'
        AND length(trim(tx_hash)) > 0
    ),

    CHECK (
        typeof(request_id) = 'text'
        AND length(trim(request_id)) > 0
    ),

    CHECK (
        typeof(resource_id) = 'text'
        AND length(trim(resource_id)) > 0
    ),

    CHECK (
        typeof(created_at) = 'text'
        AND length(trim(created_at)) > 0
    ),

    CHECK (
        delivered_at IS NULL OR (
            typeof(delivered_at) = 'text'
            AND length(trim(delivered_at)) > 0
        )
    ),

    CHECK (
        (
            status = 'PROCESSING'
            AND lease_owner IS NOT NULL
            AND typeof(lease_owner) = 'text'
            AND length(trim(lease_owner)) > 0
            AND lease_expires_at IS NOT NULL
            AND typeof(lease_expires_at) = 'integer'
        )
        OR
        (
            status <> 'PROCESSING'
            AND lease_owner IS NULL
            AND lease_expires_at IS NULL
        )
    ),

    CHECK (
        (
            status = 'DELIVERED'
            AND response_json IS NOT NULL
            AND delivered_at IS NOT NULL
        )
        OR
        (
            status <> 'DELIVERED'
            AND response_json IS NULL
            AND delivered_at IS NULL
        )
    ),

    CHECK (
        response_json IS NULL OR (
            typeof(response_json) = 'text'
            AND json_valid(response_json)
        )
    ),

    FOREIGN KEY (tx_hash)
        REFERENCES consumed_payments(tx_hash)
);

-- Conservar todos los registros originales.
INSERT INTO payment_deliveries_new (
    tx_hash,
    request_id,
    resource_id,
    status,
    response_json,
    created_at,
    delivered_at
)
SELECT
    tx_hash,
    request_id,
    resource_id,
    status,
    response_json,
    created_at,
    delivered_at
FROM payment_deliveries;

DROP TABLE payment_deliveries;

ALTER TABLE payment_deliveries_new
RENAME TO payment_deliveries;


-- Protección del fencing token.
CREATE TRIGGER payment_deliveries_fencing_monotonic
BEFORE UPDATE OF fencing_token ON payment_deliveries
WHEN NEW.fencing_token < OLD.fencing_token
BEGIN
    SELECT RAISE(ABORT, 'fencing_token cannot decrease');
END;


-- Transiciones permitidas.
CREATE TRIGGER payment_deliveries_status_transition_guard
BEFORE UPDATE OF status ON payment_deliveries
WHEN NEW.status IS NOT OLD.status
AND NOT (
    (OLD.status = 'PENDING' AND NEW.status = 'PROCESSING')
    OR
    (OLD.status = 'RETRYABLE' AND NEW.status = 'PROCESSING')
    OR
    (
        OLD.status = 'PROCESSING'
        AND NEW.status IN ('DELIVERED', 'RETRYABLE', 'FAILED')
    )
)
BEGIN
    SELECT RAISE(ABORT, 'Invalid payment delivery status transition');
END;


-- Historial de auditoría.
CREATE TABLE payment_delivery_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_hash TEXT NOT NULL,

    previous_status TEXT CHECK (
        previous_status IS NULL OR previous_status IN (
            'PENDING',
            'PROCESSING',
            'DELIVERED',
            'RETRYABLE',
            'FAILED'
        )
    ),

    new_status TEXT NOT NULL CHECK (
        new_status IN (
            'PENDING',
            'PROCESSING',
            'DELIVERED',
            'RETRYABLE',
            'FAILED'
        )
    ),

    event_type TEXT NOT NULL,
    worker_id TEXT,

    fencing_token INTEGER NOT NULL DEFAULT 0
        CHECK (fencing_token >= 0),

    previous_attempt_count INTEGER,

    new_attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK (new_attempt_count >= 0),

    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,

    FOREIGN KEY (tx_hash)
        REFERENCES payment_deliveries(tx_hash)
);

CREATE INDEX idx_delivery_events_tx_hash
ON payment_delivery_events(tx_hash, event_id);


-- Línea base para todas las entregas históricas.
INSERT INTO payment_delivery_events (
    tx_hash,
    previous_status,
    new_status,
    event_type,
    fencing_token,
    previous_attempt_count,
    new_attempt_count
)
SELECT
    tx_hash,
    NULL,
    status,
    'MIGRATION_BASELINE',
    fencing_token,
    NULL,
    attempt_count
FROM payment_deliveries;


-- Auditoría de nuevas entregas.
CREATE TRIGGER payment_deliveries_audit_insert
AFTER INSERT ON payment_deliveries
BEGIN
    INSERT INTO payment_delivery_events (
        tx_hash,
        previous_status,
        new_status,
        event_type,
        worker_id,
        fencing_token,
        previous_attempt_count,
        new_attempt_count
    )
    VALUES (
        NEW.tx_hash,
        NULL,
        NEW.status,
        'DELIVERY_CREATED',
        NEW.lease_owner,
        NEW.fencing_token,
        NULL,
        NEW.attempt_count
    );
END;


-- Auditoría de cambios de estado, lease y contador.
CREATE TRIGGER payment_deliveries_audit_update
AFTER UPDATE ON payment_deliveries
WHEN OLD.status IS NOT NEW.status
  OR OLD.fencing_token IS NOT NEW.fencing_token
  OR OLD.lease_owner IS NOT NEW.lease_owner
  OR OLD.lease_expires_at IS NOT NEW.lease_expires_at
  OR OLD.attempt_count IS NOT NEW.attempt_count
BEGIN
    INSERT INTO payment_delivery_events (
        tx_hash,
        previous_status,
        new_status,
        event_type,
        worker_id,
        fencing_token,
        previous_attempt_count,
        new_attempt_count
    )
    VALUES (
        NEW.tx_hash,
        OLD.status,
        NEW.status,
        CASE
            WHEN OLD.status IS NOT NEW.status
                THEN 'STATUS_TRANSITION'
            WHEN OLD.attempt_count IS NOT NEW.attempt_count
                THEN 'ATTEMPT_COUNT_CHANGE'
            ELSE 'LEASE_CHANGE'
        END,
        COALESCE(NEW.lease_owner, OLD.lease_owner),
        NEW.fencing_token,
        OLD.attempt_count,
        NEW.attempt_count
    );
END;


-- Protección contra modificación de eventos.
CREATE TRIGGER payment_delivery_events_no_update
BEFORE UPDATE ON payment_delivery_events
BEGIN
    SELECT RAISE(ABORT, 'Audit events are immutable');
END;


CREATE TRIGGER payment_delivery_events_no_delete
BEFORE DELETE ON payment_delivery_events
BEGIN
    SELECT RAISE(ABORT, 'Audit events are immutable');
END;


-- Registro de migraciones.
CREATE TABLE schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

INSERT INTO schema_migrations (version, name)
VALUES (1, 'CORE-003');

PRAGMA user_version = 1;

COMMIT;
