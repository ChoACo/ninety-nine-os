-- Formalize runtime-created pickup cancellation & consolidated mark tables and 'karrot' channel support.

CREATE TABLE IF NOT EXISTS mobile_pickup_marks_v2 (
    channel_code TEXT NOT NULL CHECK (channel_code IN ('band', 'bunjang', 'karrot')),
    item_key     TEXT NOT NULL,
    picked_up    INTEGER NOT NULL DEFAULT 0 CHECK (picked_up IN (0, 1)),
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (channel_code, item_key)
);

INSERT OR IGNORE INTO mobile_pickup_marks_v2 (channel_code, item_key, picked_up, updated_at)
SELECT channel_code, item_key, picked_up, updated_at
FROM mobile_pickup_marks;

DROP TABLE mobile_pickup_marks;
ALTER TABLE mobile_pickup_marks_v2 RENAME TO mobile_pickup_marks;

CREATE INDEX IF NOT EXISTS idx_mobile_pickup_marks_updated
    ON mobile_pickup_marks (channel_code, picked_up, updated_at DESC);

CREATE TABLE IF NOT EXISTS pickup_cancellations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_code TEXT NOT NULL,
    item_key     TEXT NOT NULL,
    sku_id       TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL DEFAULT '',
    cancelled_at TEXT NOT NULL,
    UNIQUE(channel_code, item_key)
);

CREATE TABLE IF NOT EXISTS consolidated_pickup_marks (
    source_store TEXT NOT NULL,
    item_key     TEXT NOT NULL,
    picked_up    INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (source_store, item_key)
);
