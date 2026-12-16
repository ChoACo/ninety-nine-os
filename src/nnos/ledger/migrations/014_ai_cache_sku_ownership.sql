ALTER TABLE vision_analysis_cache ADD COLUMN sku_id TEXT;
ALTER TABLE comparable_judge_cache ADD COLUMN sku_id TEXT;
ALTER TABLE web_anchor_cache ADD COLUMN sku_id TEXT;

CREATE INDEX IF NOT EXISTS idx_vision_analysis_cache_sku
    ON vision_analysis_cache(sku_id);
CREATE INDEX IF NOT EXISTS idx_comparable_judge_cache_sku
    ON comparable_judge_cache(sku_id);
CREATE INDEX IF NOT EXISTS idx_web_anchor_cache_sku
    ON web_anchor_cache(sku_id);
