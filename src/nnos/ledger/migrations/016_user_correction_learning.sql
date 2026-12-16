CREATE TABLE IF NOT EXISTS user_edit_corrections (
    correction_id TEXT PRIMARY KEY,
    field_name TEXT NOT NULL,
    ai_value_norm TEXT NOT NULL,
    user_value TEXT NOT NULL,
    context_brand TEXT NOT NULL DEFAULT '',
    context_size_raw TEXT NOT NULL DEFAULT '',
    hit_count INTEGER NOT NULL DEFAULT 1 CHECK (hit_count >= 1),
    updated_at TEXT NOT NULL,
    UNIQUE(field_name, ai_value_norm, user_value, context_brand, context_size_raw)
);

CREATE INDEX IF NOT EXISTS idx_user_edit_corrections_lookup
    ON user_edit_corrections(field_name, ai_value_norm, updated_at DESC);
