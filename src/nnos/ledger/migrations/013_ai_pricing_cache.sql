CREATE TABLE IF NOT EXISTS comparable_judge_cache (
    cache_key TEXT PRIMARY KEY,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at_ts REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_comparable_judge_cache_expiry
    ON comparable_judge_cache(expires_at_ts);

CREATE TABLE IF NOT EXISTS web_anchor_cache (
    cache_key TEXT PRIMARY KEY,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at_ts REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_web_anchor_cache_expiry
    ON web_anchor_cache(expires_at_ts);
