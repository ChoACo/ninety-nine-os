CREATE TABLE IF NOT EXISTS sale_outcomes (
    outcome_id                 TEXT PRIMARY KEY,
    sku_id                     TEXT NOT NULL UNIQUE REFERENCES skus(sku_id) ON DELETE CASCADE,
    channel_code               TEXT NOT NULL CHECK (
        channel_code IN ('BUNJANG', 'DIRECT_CHAT', 'FRUITS', 'BAND', 'KARROT', 'OTHER')
    ),
    brand                      TEXT NOT NULL DEFAULT '',
    category                   TEXT NOT NULL DEFAULT '',
    size                       TEXT NOT NULL DEFAULT '',
    gender_target              TEXT NOT NULL DEFAULT '',
    market_tier                TEXT NOT NULL DEFAULT 'MAINSTREAM',
    visual_condition_grade     TEXT NOT NULL DEFAULT 'A',
    garment_season             TEXT NOT NULL DEFAULT 'ALL_SEASON',
    initial_list_price_krw     INTEGER NOT NULL,
    final_sold_price_krw       INTEGER NOT NULL,
    days_to_sell               INTEGER,
    views_at_sale              INTEGER,
    likes_at_sale              INTEGER,
    sold_at                    TEXT NOT NULL,
    source                     TEXT NOT NULL CHECK (source IN ('BUNJANG_SYNC', 'MANUAL_CONFIRM')),
    notes                      TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sale_outcomes_market_bucket
    ON sale_outcomes(brand, category, market_tier, sold_at DESC);

CREATE INDEX IF NOT EXISTS idx_sale_outcomes_brand_tier
    ON sale_outcomes(brand, market_tier, sold_at DESC);

CREATE INDEX IF NOT EXISTS idx_sale_outcomes_category_tier
    ON sale_outcomes(category, market_tier, sold_at DESC);
