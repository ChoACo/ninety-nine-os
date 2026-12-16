CREATE TABLE IF NOT EXISTS historical_sale_records (
    record_id              TEXT PRIMARY KEY,
    external_order_id      TEXT NOT NULL,
    remote_listing_id      TEXT NOT NULL DEFAULT '',
    channel_code           TEXT NOT NULL DEFAULT 'BUNJANG',
    raw_title              TEXT NOT NULL,
    brand                  TEXT NOT NULL DEFAULT '',
    category               TEXT NOT NULL DEFAULT '',
    size                   TEXT NOT NULL DEFAULT '',
    market_tier            TEXT NOT NULL DEFAULT 'MAINSTREAM',
    garment_season         TEXT NOT NULL DEFAULT 'ALL_SEASON',
    sold_price_krw         INTEGER NOT NULL,
    sold_at                TEXT NOT NULL,
    sold_month             INTEGER NOT NULL,
    days_to_sell           INTEGER,
    views_at_sale          INTEGER,
    likes_at_sale          INTEGER,
    source                 TEXT NOT NULL DEFAULT 'BUNJANG_HISTORY_SEED',
    imported_at            TEXT NOT NULL,
    UNIQUE(channel_code, external_order_id, raw_title)
);

CREATE INDEX IF NOT EXISTS idx_historical_sale_records_brand_category_tier
    ON historical_sale_records(brand, category, market_tier);
CREATE INDEX IF NOT EXISTS idx_historical_sale_records_brand_tier
    ON historical_sale_records(brand, market_tier);
CREATE INDEX IF NOT EXISTS idx_historical_sale_records_category_tier
    ON historical_sale_records(category, market_tier);
