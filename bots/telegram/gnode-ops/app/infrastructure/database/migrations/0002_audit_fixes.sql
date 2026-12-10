-- Audit fixes (rc1 review). Applied inside one transaction; checksum recorded like 0001.
-- NEVER edit after release; add 0003_*.sql instead.

-- Notifications: flap window must run from when the alert resolved, not when it was created;
-- group-merged members remember which digest lead absorbed them so dedup/resolve can follow it.
ALTER TABLE notifications ADD COLUMN resolved_at REAL;
ALTER TABLE notifications ADD COLUMN merged_into INTEGER REFERENCES notifications(id) ON DELETE SET NULL;
CREATE INDEX idx_notifications_merged_into ON notifications(merged_into);

-- Deliveries: `attempts` counts non-rate-limit attempts (existing semantics); `total_attempts`
-- counts every attempt including HTTP 429 so rate-limit retries are capped too.
ALTER TABLE notification_deliveries ADD COLUMN total_attempts INTEGER NOT NULL DEFAULT 0;
UPDATE notification_deliveries SET total_attempts = attempts;

-- Audit hash chain: each new row stores sha256(prev_hash || canonical row fields).
-- Rows written before this migration (and legacy-imported rows) keep NULL hashes and are
-- skipped by verification; the first hashed row after a prune is treated as the anchor.
ALTER TABLE audit_events ADD COLUMN prev_hash TEXT;
ALTER TABLE audit_events ADD COLUMN entry_hash TEXT;

-- System-monitor alert state, persisted so a restart resolves/re-alerts correctly instead
-- of forgetting which threshold alerts were active (and the sustained-CPU sample count).
CREATE TABLE system_alert_state (
    key         TEXT PRIMARY KEY,
    active      INTEGER NOT NULL DEFAULT 0,
    consecutive INTEGER NOT NULL DEFAULT 0,
    updated_at  REAL NOT NULL DEFAULT 0
);
