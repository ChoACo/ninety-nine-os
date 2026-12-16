CREATE TABLE IF NOT EXISTS vision_analysis_cache (
    cache_key TEXT PRIMARY KEY,
    model_name TEXT NOT NULL,
    image_sha256_sequence_json TEXT NOT NULL,
    locked_fields_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS learned_brand_aliases (
    raw_text_pattern TEXT NOT NULL COLLATE NOCASE,
    canonical_brand TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (raw_text_pattern, canonical_brand)
);

CREATE INDEX IF NOT EXISTS idx_learned_brand_aliases_canonical
    ON learned_brand_aliases(canonical_brand COLLATE NOCASE);
