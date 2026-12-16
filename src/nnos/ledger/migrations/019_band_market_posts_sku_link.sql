ALTER TABLE band_market_posts ADD COLUMN sku_id TEXT REFERENCES skus(sku_id);
CREATE INDEX IF NOT EXISTS idx_band_market_posts_sku_id ON band_market_posts(sku_id);
