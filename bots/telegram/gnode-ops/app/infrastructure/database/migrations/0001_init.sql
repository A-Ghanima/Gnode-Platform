-- Gnode Operations Bot: initial schema.
-- Applied inside one transaction by app.infrastructure.database.db.Database.
-- NEVER edit this file after release: its sha256 is recorded and a mismatch aborts start-up. Add 0002_*.sql instead.

-- ---------------------------------------------------------------- identity & access
CREATE TABLE roles (
    name        TEXT PRIMARY KEY,
    rank        INTEGER NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT ''
);
CREATE TABLE permissions (
    name        TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT ''
);
CREATE TABLE role_permissions (
    role       TEXT NOT NULL REFERENCES roles(name) ON DELETE CASCADE,
    permission TEXT NOT NULL REFERENCES permissions(name) ON DELETE CASCADE,
    PRIMARY KEY (role, permission)
);
CREATE TABLE users (
    telegram_id  INTEGER PRIMARY KEY,
    username     TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    role         TEXT NOT NULL REFERENCES roles(name),
    status       TEXT NOT NULL CHECK (status IN ('active', 'pending', 'blocked')),
    language     TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'ar')),
    is_bootstrap INTEGER NOT NULL DEFAULT 0,          -- listed in SUPER_ADMIN_IDS; re-asserted at every start
    created_at   REAL NOT NULL,
    created_by   INTEGER,
    last_seen    REAL,
    legacy_ref   TEXT UNIQUE
);
CREATE INDEX idx_users_status ON users(status);

CREATE TABLE user_settings (
    user_id INTEGER NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
    key     TEXT NOT NULL,
    value   TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE TABLE system_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL,
    updated_by INTEGER
);

-- ---------------------------------------------------------------- infrastructure inventory
CREATE TABLE services (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('service', 'base_image', 'custom')),
    group_id      TEXT NOT NULL,
    image         TEXT,
    critical      INTEGER NOT NULL DEFAULT 0,
    stateful      INTEGER NOT NULL DEFAULT 0,
    update_policy TEXT NOT NULL DEFAULT 'manual',
    enabled       INTEGER NOT NULL DEFAULT 1,
    inventory     TEXT NOT NULL DEFAULT '{}'          -- full inventory entry as JSON
);
CREATE TABLE containers (
    name          TEXT PRIMARY KEY,
    service_id    TEXT REFERENCES services(id) ON DELETE SET NULL,
    project       TEXT,
    compose_svc   TEXT,
    first_seen    REAL NOT NULL,
    last_seen     REAL NOT NULL,
    restart_count INTEGER NOT NULL DEFAULT 0,
    last_state    TEXT,
    last_health   TEXT
);

-- ---------------------------------------------------------------- unified operation history
CREATE TABLE operations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL,                    -- backup | update | docker | restore_test | ...
    target          TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL CHECK (status IN
                      ('running', 'success', 'partial', 'failed', 'blocked', 'aborted', 'interrupted', 'cancelled', 'dry_run')),
    requested_by    INTEGER NOT NULL DEFAULT 0,
    role            TEXT NOT NULL DEFAULT '',
    dry_run         INTEGER NOT NULL DEFAULT 0,
    previous_state  TEXT,
    requested_state TEXT,
    started_at      REAL NOT NULL,
    finished_at     REAL,
    heartbeat_at    REAL,
    summary         TEXT,
    error_class     TEXT,
    log             TEXT NOT NULL DEFAULT '',
    legacy_ref      TEXT UNIQUE
);
CREATE INDEX idx_operations_kind_started ON operations(kind, started_at DESC);
CREATE INDEX idx_operations_status ON operations(status);

CREATE TABLE audit_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             REAL NOT NULL,
    user_id        INTEGER NOT NULL,
    role           TEXT NOT NULL DEFAULT '',
    operation_id   INTEGER REFERENCES operations(id) ON DELETE SET NULL,
    event_type     TEXT NOT NULL,
    target         TEXT NOT NULL DEFAULT '',
    previous_state TEXT,
    requested_state TEXT,
    result         TEXT NOT NULL CHECK (result IN ('ok', 'denied', 'failed', 'blocked', 'info')),
    duration_ms    INTEGER,
    failure_reason TEXT,
    details        TEXT NOT NULL DEFAULT '{}',        -- redacted JSON
    legacy_ref     TEXT UNIQUE
);
CREATE INDEX idx_audit_ts ON audit_events(ts DESC);
CREATE INDEX idx_audit_user ON audit_events(user_id, ts DESC);
CREATE INDEX idx_audit_type ON audit_events(event_type, ts DESC);

CREATE TABLE confirmations (
    token           TEXT PRIMARY KEY,
    user_id         INTEGER NOT NULL,
    operation       TEXT NOT NULL,
    target          TEXT NOT NULL,
    plan_hash       TEXT NOT NULL,
    params          TEXT NOT NULL DEFAULT '{}',
    created_at      REAL NOT NULL,
    expires_at      REAL NOT NULL,
    requires_second INTEGER NOT NULL DEFAULT 0,
    approver_id     INTEGER,
    approved_at     REAL,
    used_at         REAL,
    used_note       TEXT
);
CREATE INDEX idx_confirmations_expiry ON confirmations(expires_at);

-- ---------------------------------------------------------------- backups
CREATE TABLE backup_targets (
    id          TEXT PRIMARY KEY,
    type        TEXT NOT NULL CHECK (type IN ('mariadb', 'mysql', 'postgres', 'sqlite', 'files')),
    kind        TEXT NOT NULL CHECK (kind IN ('database', 'application', 'config')),
    description TEXT NOT NULL DEFAULT '',
    config      TEXT NOT NULL DEFAULT '{}',           -- non-secret parameters only
    critical    INTEGER NOT NULL DEFAULT 0,
    enabled     INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE backup_destinations (
    id      TEXT PRIMARY KEY,
    type    TEXT NOT NULL CHECK (type IN ('local', 's3', 'remote', 'telegram')),
    role    TEXT NOT NULL CHECK (role IN ('primary', 'replica', 'notify')),
    config  TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE backup_jobs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id INTEGER REFERENCES operations(id) ON DELETE SET NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('full', 'database', 'application', 'single', 'pre_update')),
    trigger      TEXT NOT NULL CHECK (trigger IN ('manual', 'schedule', 'pre_update', 'api')),
    requested_by INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL CHECK (status IN ('running', 'success', 'partial', 'failed', 'interrupted', 'cancelled')),
    started_at   REAL NOT NULL,
    finished_at  REAL,
    summary      TEXT
);
CREATE INDEX idx_backup_jobs_started ON backup_jobs(started_at DESC);
CREATE TABLE backup_artifacts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        INTEGER NOT NULL REFERENCES backup_jobs(id) ON DELETE CASCADE,
    target_id     TEXT NOT NULL,
    path          TEXT NOT NULL UNIQUE,
    size_bytes    INTEGER NOT NULL,
    sha256        TEXT NOT NULL,
    created_at    REAL NOT NULL,
    consistency   TEXT NOT NULL,                      -- how consistency was achieved (online-backup, single-transaction, ...)
    tool          TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'present' CHECK (status IN ('present', 'deleted', 'missing', 'corrupt')),
    verify_status TEXT NOT NULL DEFAULT 'unverified' CHECK (verify_status IN ('unverified', 'ok', 'failed')),
    verified_at   REAL,
    pinned        INTEGER NOT NULL DEFAULT 0,         -- restore point referenced by an update; retention must not delete it
    manifest      TEXT NOT NULL DEFAULT '{}',
    deleted_at    REAL,
    delete_reason TEXT
);
CREATE INDEX idx_artifacts_target ON backup_artifacts(target_id, created_at DESC);
CREATE TABLE backup_deliveries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_id  INTEGER NOT NULL REFERENCES backup_artifacts(id) ON DELETE CASCADE,
    destination  TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('pending', 'delivered', 'failed', 'skipped')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT,
    remote_ref   TEXT,
    verified     INTEGER NOT NULL DEFAULT 0,
    delivered_at REAL,
    UNIQUE (artifact_id, destination)
);

-- ---------------------------------------------------------------- updates
CREATE TABLE update_checks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id TEXT NOT NULL,
    group_id   TEXT NOT NULL,
    status     TEXT NOT NULL,
    installed  TEXT,
    latest     TEXT,
    detail     TEXT,
    data       TEXT NOT NULL DEFAULT '{}',
    checked_at REAL NOT NULL
);
CREATE INDEX idx_update_checks_service ON update_checks(service_id, checked_at DESC);
CREATE TABLE update_operations (
    operation_id      INTEGER PRIMARY KEY REFERENCES operations(id) ON DELETE CASCADE,
    group_id          TEXT NOT NULL,
    from_version      TEXT,
    to_version        TEXT,
    previous_image_id TEXT,                           -- what to roll back to
    previous_digest   TEXT,
    previous_tag      TEXT,
    compose_backup    TEXT,                           -- directory holding the previous compose/.env files
    backup_artifact   INTEGER REFERENCES backup_artifacts(id) ON DELETE SET NULL,
    recovery_plan     TEXT
);
CREATE TABLE dismissed_updates (
    group_id     TEXT NOT NULL,
    version_key  TEXT NOT NULL,
    dismissed_at REAL NOT NULL,
    dismissed_by INTEGER,
    PRIMARY KEY (group_id, version_key)
);
CREATE TABLE http_cache (
    key        TEXT PRIMARY KEY,
    etag       TEXT,
    body       TEXT NOT NULL,
    fetched_at REAL NOT NULL
);

-- ---------------------------------------------------------------- notifications
CREATE TABLE notifications (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint      TEXT NOT NULL,
    category         TEXT NOT NULL,
    severity         TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'error', 'critical')),
    title            TEXT NOT NULL,
    body             TEXT NOT NULL DEFAULT '',
    group_key        TEXT,
    status           TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed', 'suppressed', 'resolved')),
    created_at       REAL NOT NULL,
    due_at           REAL NOT NULL,
    sent_at          REAL,
    suppressed_count INTEGER NOT NULL DEFAULT 0,
    legacy_ref       TEXT UNIQUE
);
CREATE INDEX idx_notifications_fp ON notifications(fingerprint, created_at DESC);
CREATE INDEX idx_notifications_pending ON notifications(status, due_at);
CREATE TABLE notification_deliveries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
    user_id         INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    last_error      TEXT,
    message_id      INTEGER,
    sent_at         REAL,
    UNIQUE (notification_id, user_id)
);
CREATE INDEX idx_deliveries_due ON notification_deliveries(status, next_attempt_at);

-- ---------------------------------------------------------------- scheduling & locking
CREATE TABLE schedules (
    id            TEXT PRIMARY KEY,
    job_type      TEXT NOT NULL,
    spec          TEXT NOT NULL,                      -- JSON: {"type": "daily", "at": "02:00"} ...
    timezone      TEXT NOT NULL,
    enabled       INTEGER NOT NULL DEFAULT 1,
    missed_policy TEXT NOT NULL DEFAULT 'skip' CHECK (missed_policy IN ('skip', 'run_once')),
    params        TEXT NOT NULL DEFAULT '{}',
    last_run_at   REAL,
    next_run_at   REAL,
    created_by    INTEGER
);
CREATE TABLE job_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id TEXT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    started_at  REAL NOT NULL,
    finished_at REAL,
    status      TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed', 'skipped_missed', 'skipped_busy')),
    detail      TEXT
);
CREATE TABLE locks (
    name         TEXT PRIMARY KEY,
    owner        TEXT NOT NULL,
    acquired_at  REAL NOT NULL,
    expires_at   REAL NOT NULL
);
