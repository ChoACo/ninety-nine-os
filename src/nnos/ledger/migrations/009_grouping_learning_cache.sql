CREATE TABLE IF NOT EXISTS grouping_boundary_history (
    after_image_sha256 TEXT NOT NULL,
    before_image_sha256 TEXT NOT NULL,
    after_shot_type TEXT NOT NULL,
    before_shot_type TEXT NOT NULL,
    is_cut INTEGER NOT NULL CHECK (is_cut IN (0, 1)),
    confirmation_count INTEGER NOT NULL DEFAULT 1 CHECK (confirmation_count > 0),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (after_image_sha256, before_image_sha256)
);

CREATE INDEX IF NOT EXISTS idx_grouping_boundary_pattern
    ON grouping_boundary_history(after_shot_type, before_shot_type, is_cut);

CREATE TABLE IF NOT EXISTS image_shot_classification_cache (
    sha256 TEXT PRIMARY KEY,
    shot_type TEXT NOT NULL CHECK (shot_type IN (
        'FRONT', 'BACK', 'UPPER', 'DETAIL', 'DEFECT',
        'TAG', 'CARE_LABEL', 'ETC', 'UNKNOWN'
    )),
    confidence REAL NOT NULL DEFAULT 0.0 CHECK (confidence BETWEEN 0.0 AND 1.0),
    rotation_degrees INTEGER NOT NULL DEFAULT 0
        CHECK (rotation_degrees IN (0, 90, 180, 270)),
    rotation_confidence REAL NOT NULL DEFAULT 0.0
        CHECK (rotation_confidence BETWEEN 0.0 AND 1.0),
    model TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
