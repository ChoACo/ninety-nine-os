CREATE TABLE IF NOT EXISTS market_visual_vectors (
    vector_key TEXT PRIMARY KEY,
    model_id TEXT NOT NULL,
    dim INTEGER NOT NULL CHECK (dim > 0),
    vector_blob BLOB NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_market_visual_vectors_model
    ON market_visual_vectors(model_id, vector_key);
