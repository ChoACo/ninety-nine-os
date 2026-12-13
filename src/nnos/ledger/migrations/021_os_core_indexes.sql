-- PR-33.2 (Track 2: OS Core Precision Rebuilding)
-- Composite indexes for hot inventory matrix, price audit, and 30d sales queries.

CREATE INDEX IF NOT EXISTS idx_skus_state_sold_at
    ON skus(state, sold_at DESC);

CREATE INDEX IF NOT EXISTS idx_skus_state_price
    ON skus(state, base_list_price_krw DESC);

CREATE INDEX IF NOT EXISTS idx_channel_listings_sku_channel_status
    ON channel_listings(sku_id, channel_code, listing_status);

CREATE INDEX IF NOT EXISTS idx_sale_outcomes_sold_at
    ON sale_outcomes(sold_at DESC);
