CREATE TABLE IF NOT EXISTS market_warehouse_listings (
    warehouse_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL CHECK (platform IN ('bunjang', 'karrot', 'joongna', 'fruitsfamily')),
    remote_key TEXT NOT NULL,
    brand_key TEXT NOT NULL,
    category_key TEXT NOT NULL,
    gender_target TEXT NOT NULL DEFAULT 'UNISEX',
    is_kids INTEGER NOT NULL DEFAULT 0 CHECK (is_kids IN (0, 1)),
    title TEXT NOT NULL,
    price_krw INTEGER NOT NULL CHECK (price_krw >= 0),
    status TEXT NOT NULL CHECK (status IN ('AVAILABLE', 'SOLD')),
    thumbnail_url TEXT NOT NULL DEFAULT '',
    listing_url TEXT NOT NULL DEFAULT '',
    posted_at_ts REAL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    observed_sold_at TEXT,
    price_history_json TEXT NOT NULL DEFAULT '[]',
    UNIQUE(platform, remote_key)
);

CREATE INDEX IF NOT EXISTS idx_mw_bucket
    ON market_warehouse_listings(brand_key, category_key, is_kids, status, posted_at_ts DESC);
CREATE INDEX IF NOT EXISTS idx_mw_last_seen
    ON market_warehouse_listings(last_seen_at DESC);
