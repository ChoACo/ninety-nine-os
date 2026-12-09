ALTER TABLE band_market_posts ADD COLUMN read_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE band_market_posts ADD COLUMN author_name TEXT NOT NULL DEFAULT '';
ALTER TABLE band_market_posts ADD COLUMN photo_urls_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE band_market_posts ADD COLUMN feature_tags_json TEXT NOT NULL DEFAULT '[]';
