CREATE TABLE IF NOT EXISTS optimization_proposals (
    proposal_id             TEXT PRIMARY KEY,
    sku_id                  TEXT NOT NULL REFERENCES skus(sku_id) ON DELETE CASCADE,
    proposal_type           TEXT NOT NULL CHECK (
        proposal_type IN ('PRICE', 'TITLE', 'DESCRIPTION', 'TAGS', 'COMBINED')
    ),
    diagnosis_code          TEXT NOT NULL CHECK (
        diagnosis_code IN ('PRICE_RESISTANCE', 'LOW_EXPOSURE', 'LOW_CONVERSION', 'SEASON_READY')
    ),
    reason_text             TEXT NOT NULL DEFAULT '',
    current_payload_json    TEXT NOT NULL,
    proposed_payload_json   TEXT NOT NULL,
    status                  TEXT NOT NULL CHECK (
        status IN ('PENDING', 'APPROVED', 'APPLIED', 'REJECTED')
    ),
    rejected_reason         TEXT NOT NULL DEFAULT '',
    created_at              TEXT NOT NULL,
    resolved_at             TEXT
);

CREATE INDEX IF NOT EXISTS idx_optimization_proposals_status_created
    ON optimization_proposals(status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_optimization_proposals_sku_diagnosis_status
    ON optimization_proposals(sku_id, diagnosis_code, status, created_at DESC);
