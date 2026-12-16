CREATE TABLE IF NOT EXISTS warehouse_text_vectors (
    listing_key TEXT PRIMARY KEY,
    model_id TEXT NOT NULL,
    vector_f16 BLOB NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_warehouse_text_vectors_model
    ON warehouse_text_vectors(model_id, listing_key);
