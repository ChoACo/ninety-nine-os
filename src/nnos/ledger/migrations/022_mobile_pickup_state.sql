-- Mobile store pickup checklist state for sold Band and Bunjang items (PR-90).

CREATE TABLE IF NOT EXISTS mobile_pickup_marks (
    channel_code TEXT NOT NULL CHECK (channel_code IN ('band', 'bunjang')),
    item_key     TEXT NOT NULL,
    picked_up    INTEGER NOT NULL DEFAULT 0 CHECK (picked_up IN (0, 1)),
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (channel_code, item_key)
);

CREATE INDEX IF NOT EXISTS idx_mobile_pickup_marks_updated
    ON mobile_pickup_marks (channel_code, picked_up, updated_at DESC);
