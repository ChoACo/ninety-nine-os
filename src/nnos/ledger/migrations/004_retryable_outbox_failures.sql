-- Retryable adapter failures are distinct from ambiguous external submissions.
-- Rebuild the table to extend its status CHECK constraint without rewriting rows.
CREATE TABLE outbox_jobs_v4 (
    job_id                 TEXT PRIMARY KEY,
    idempotency_key        TEXT NOT NULL UNIQUE,
    job_type               TEXT NOT NULL
                           CHECK (job_type IN ('PUBLISH', 'UPDATE_PRICE', 'DELIST', 'LIQUIDATE_DELIST')),
    priority               INTEGER NOT NULL DEFAULT 100,
    sku_id                 TEXT NOT NULL REFERENCES skus(sku_id) ON DELETE RESTRICT,
    listing_id             TEXT REFERENCES channel_listings(listing_id) ON DELETE RESTRICT,
    channel_code           TEXT NOT NULL
                           CHECK (channel_code IN ('bunjang', 'fruits', 'band', 'karrot', 'charan', 'joongna')),
    account_id             TEXT NOT NULL DEFAULT 'default',
    payload_json           TEXT NOT NULL DEFAULT '{}',
    status                 TEXT NOT NULL DEFAULT 'PENDING'
                           CHECK (status IN ('PENDING', 'IN_FLIGHT', 'DONE', 'FAILED', 'RECONCILE_REQUIRED', 'DEAD')),
    attempt_count          INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    available_at           TEXT NOT NULL,
    lease_expires_at       TEXT,
    locked_by              TEXT,
    last_error             TEXT NOT NULL DEFAULT '',
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);

INSERT INTO outbox_jobs_v4 (
    job_id, idempotency_key, job_type, priority, sku_id, listing_id,
    channel_code, account_id, payload_json, status, attempt_count,
    available_at, lease_expires_at, locked_by, last_error, created_at, updated_at
)
SELECT
    job_id, idempotency_key, job_type, priority, sku_id, listing_id,
    channel_code, account_id, payload_json, status, attempt_count,
    available_at, lease_expires_at, locked_by, last_error, created_at, updated_at
FROM outbox_jobs;

DROP TABLE outbox_jobs;
ALTER TABLE outbox_jobs_v4 RENAME TO outbox_jobs;

CREATE INDEX idx_outbox_dispatch
    ON outbox_jobs(status, priority ASC, available_at ASC)
    WHERE status = 'PENDING';
CREATE INDEX idx_outbox_stale_leases
    ON outbox_jobs(status, lease_expires_at)
    WHERE status = 'IN_FLIGHT';
