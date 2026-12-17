-- ============================================================================
-- Migration 024: Formalize OFFLINE (매장), DIRECT, and OTHER sale channels
-- ============================================================================

PRAGMA foreign_keys = OFF;
DROP TRIGGER IF EXISTS trg_sku_events_immutable_delete;

CREATE TABLE IF NOT EXISTS skus_v24_new (
    sku_id                 TEXT PRIMARY KEY,
    sku_code               TEXT NOT NULL UNIQUE,
    content_uid            TEXT NOT NULL UNIQUE,
    state                  TEXT NOT NULL DEFAULT 'SOURCED'
                           CHECK (state IN (
                               'SOURCED', 'PHOTOGRAPHED', 'ANALYZED',
                               'LISTED', 'ROTATING', 'SOLD', 'LIQUIDATED'
                           )),
    lock_version           INTEGER NOT NULL DEFAULT 1 CHECK (lock_version >= 1),

    title                  TEXT NOT NULL DEFAULT '',
    seo_title              TEXT NOT NULL DEFAULT '',
    brand                  TEXT NOT NULL DEFAULT '',
    size                   TEXT NOT NULL DEFAULT 'Free',
    category               TEXT NOT NULL DEFAULT '기타',
    gender_target          TEXT NOT NULL DEFAULT 'MEN'
                           CHECK (gender_target IN ('MEN', 'WOMEN', 'KIDS', 'UNISEX')),
    color                  TEXT NOT NULL DEFAULT '',
    material               TEXT NOT NULL DEFAULT '',
    condition_grade        TEXT NOT NULL DEFAULT '사용감 적음',
    condition_notes        TEXT NOT NULL DEFAULT '',
    description            TEXT NOT NULL DEFAULT '',
    measurements_json      TEXT NOT NULL DEFAULT '{}',
    attributes_json        TEXT NOT NULL DEFAULT '{}',

    sourcing_cost_krw      INTEGER NOT NULL DEFAULT 0 CHECK (sourcing_cost_krw >= 0),
    base_list_price_krw    INTEGER NOT NULL DEFAULT 0 CHECK (base_list_price_krw >= 0),
    band_list_price_krw    INTEGER NOT NULL DEFAULT 0 CHECK (band_list_price_krw >= 0),
    final_sold_price       INTEGER CHECK (final_sold_price IS NULL OR final_sold_price >= 0),
    sold_channel           TEXT CHECK (
                               sold_channel IS NULL OR sold_channel IN (
                                   'bunjang', 'fruits', 'band', 'karrot', 'charan',
                                   'joongna', 'storefront', 'offline', 'other'
                               )
                           ),
    sold_account_id        TEXT,
    sold_reference_url     TEXT,

    sourced_at             TEXT NOT NULL,
    first_listed_at        TEXT,
    sold_at                TEXT,
    liquidated_at          TEXT,
    updated_at             TEXT NOT NULL,

    CHECK (
        state != 'SOLD'
        OR (final_sold_price IS NOT NULL AND final_sold_price >= 0 AND sold_channel IS NOT NULL)
    )
);

INSERT INTO skus_v24_new SELECT * FROM skus;
DROP TABLE skus;
ALTER TABLE skus_v24_new RENAME TO skus;

CREATE INDEX IF NOT EXISTS idx_skus_state ON skus(state);
CREATE INDEX IF NOT EXISTS idx_skus_brand_category ON skus(brand, category);
CREATE INDEX IF NOT EXISTS idx_skus_first_listed_at
    ON skus(first_listed_at)
    WHERE state IN ('LISTED', 'ROTATING');
CREATE INDEX IF NOT EXISTS idx_skus_state_sold_at ON skus(state, sold_at);
CREATE INDEX IF NOT EXISTS idx_skus_state_updated_at ON skus(state, updated_at);

CREATE TABLE IF NOT EXISTS sale_outcomes_v24_new (
    outcome_id                 TEXT PRIMARY KEY,
    sku_id                     TEXT NOT NULL UNIQUE REFERENCES skus(sku_id) ON DELETE CASCADE,
    channel_code               TEXT NOT NULL CHECK (
        channel_code IN (
            'BUNJANG', 'DIRECT_CHAT', 'DIRECT', 'OFFLINE',
            'FRUITS', 'BAND', 'KARROT', 'STOREFRONT', 'OTHER'
        )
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

INSERT INTO sale_outcomes_v24_new SELECT * FROM sale_outcomes;
DROP TABLE sale_outcomes;
ALTER TABLE sale_outcomes_v24_new RENAME TO sale_outcomes;

CREATE INDEX IF NOT EXISTS idx_sale_outcomes_market_bucket
    ON sale_outcomes(brand, category, market_tier, sold_at DESC);
CREATE INDEX IF NOT EXISTS idx_sale_outcomes_brand_tier
    ON sale_outcomes(brand, market_tier, sold_at DESC);
CREATE INDEX IF NOT EXISTS idx_sale_outcomes_category_tier
    ON sale_outcomes(category, market_tier, sold_at DESC);
CREATE INDEX IF NOT EXISTS idx_sale_outcomes_channel_sold_at
    ON sale_outcomes(channel_code, sold_at DESC);

CREATE TRIGGER trg_sku_events_immutable_delete
BEFORE DELETE ON sku_events
WHEN EXISTS (
    SELECT 1
    FROM skus
    WHERE sku_id = OLD.sku_id
      AND state NOT IN ('SOURCED', 'PHOTOGRAPHED', 'ANALYZED', 'LIQUIDATED')
)
BEGIN
    SELECT RAISE(ABORT, 'sku_events table is append-only immutable');
END;

PRAGMA foreign_keys = ON;
