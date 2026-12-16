-- ============================================================================
-- Ninety-Nine OS v2.1 — Initial SSOT Ledger Schema (SQLite WAL)
-- ============================================================================

-- 1. skus: Master Single Source of Truth (SSOT) inventory ledger
CREATE TABLE IF NOT EXISTS skus (
    sku_id                 TEXT PRIMARY KEY,
    sku_code               TEXT NOT NULL UNIQUE,
    content_uid            TEXT NOT NULL UNIQUE,
    state                  TEXT NOT NULL DEFAULT 'SOURCED'
                           CHECK (state IN (
                               'SOURCED', 'PHOTOGRAPHED', 'ANALYZED',
                               'LISTED', 'ROTATING', 'SOLD', 'LIQUIDATED'
                           )),
    lock_version           INTEGER NOT NULL DEFAULT 1 CHECK (lock_version >= 1),

    -- Normalized domain catalog fields
    title                  TEXT NOT NULL DEFAULT '',
    seo_title              TEXT NOT NULL DEFAULT '',
    brand                  TEXT NOT NULL DEFAULT '',
    size                   TEXT NOT NULL DEFAULT 'Free',
    category               TEXT NOT NULL DEFAULT '기타',
    gender_target          TEXT NOT NULL DEFAULT 'MEN'
                           CHECK (gender_target IN ('MEN', 'WOMEN', 'KIDS', 'UNISEX')),
    color                  TEXT NOT NULL DEFAULT '',
    material               TEXT NOT NULL DEFAULT '',
    condition_grade        TEXT NOT NULL DEFAULT '사용감 적음',
    condition_notes        TEXT NOT NULL DEFAULT '',
    description            TEXT NOT NULL DEFAULT '',
    measurements_json      TEXT NOT NULL DEFAULT '{}',
    attributes_json        TEXT NOT NULL DEFAULT '{}',

    -- Integer KRW financial ledger (no floating point)
    sourcing_cost_krw      INTEGER NOT NULL DEFAULT 0 CHECK (sourcing_cost_krw >= 0),
    base_list_price_krw    INTEGER NOT NULL DEFAULT 0 CHECK (base_list_price_krw >= 0),
    band_list_price_krw    INTEGER NOT NULL DEFAULT 0 CHECK (band_list_price_krw >= 0),
    final_sold_price       INTEGER CHECK (final_sold_price IS NULL OR final_sold_price >= 0),
    sold_channel           TEXT CHECK (
                               sold_channel IS NULL OR sold_channel IN (
                                   'bunjang', 'fruits', 'band', 'karrot', 'charan', 'joongna'
                               )
                           ),
    sold_account_id        TEXT,
    sold_reference_url     TEXT,

    -- Lifecycle timestamps (ISO-8601 KST)
    sourced_at             TEXT NOT NULL,
    first_listed_at        TEXT,
    sold_at                TEXT,
    liquidated_at          TEXT,
    updated_at             TEXT NOT NULL,

    -- Defense-in-depth invariant: SOLD requires final_sold_price & sold_channel
    CHECK (
        state != 'SOLD'
        OR (final_sold_price IS NOT NULL AND final_sold_price >= 0 AND sold_channel IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_skus_state ON skus(state);
CREATE INDEX IF NOT EXISTS idx_skus_brand_category ON skus(brand, category);
CREATE INDEX IF NOT EXISTS idx_skus_first_listed_at
    ON skus(first_listed_at)
    WHERE state IN ('LISTED', 'ROTATING');

-- ============================================================================
-- 2. sku_media: Original captures, GPU studio renders, VTON shots & 30d tiers
-- ============================================================================
CREATE TABLE IF NOT EXISTS sku_media (
    media_id               TEXT PRIMARY KEY,
    sku_id                 TEXT NOT NULL REFERENCES skus(sku_id) ON DELETE RESTRICT,
    sort_order             INTEGER NOT NULL DEFAULT 0,
    shot_type              TEXT NOT NULL DEFAULT 'ETC'
                           CHECK (shot_type IN (
                               'FRONT', 'BACK', 'UPPER', 'DETAIL',
                               'DEFECT', 'TAG', 'CARE_LABEL', 'ETC', 'UNKNOWN'
                           )),
    media_role             TEXT NOT NULL DEFAULT 'ORIGINAL'
                           CHECK (media_role IN ('ORIGINAL', 'STUDIO_SHADOW', 'STUDIO_VTON')),
    original_path          TEXT NOT NULL,
    original_sha256        TEXT NOT NULL,
    studio_path            TEXT,
    studio_sha256          TEXT,
    phash_hex              TEXT,
    local_ocr_text         TEXT NOT NULL DEFAULT '',
    rotation_degrees       INTEGER NOT NULL DEFAULT 0 CHECK (rotation_degrees IN (0, 90, 180, 270)),
    is_primary             INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
    storage_tier           TEXT NOT NULL DEFAULT 'HOT_SSD'
                           CHECK (storage_tier IN ('HOT_SSD', 'COLD_ARCHIVED', 'PURGED_VECTOR_KEPT')),
    archive_pack_path      TEXT,
    captured_at            TEXT,
    archived_at            TEXT,
    created_at             TEXT NOT NULL,
    UNIQUE(sku_id, media_role, original_sha256)
);

CREATE INDEX IF NOT EXISTS idx_sku_media_sku_sort
    ON sku_media(sku_id, is_primary DESC, sort_order ASC);
CREATE INDEX IF NOT EXISTS idx_sku_media_archivable
    ON sku_media(storage_tier, sku_id)
    WHERE storage_tier = 'HOT_SSD';

-- ============================================================================
-- 3. channel_listings: Per-channel / per-account exposure & delist targets
-- ============================================================================
CREATE TABLE IF NOT EXISTS channel_listings (
    listing_id             TEXT PRIMARY KEY,
    sku_id                 TEXT NOT NULL REFERENCES skus(sku_id) ON DELETE RESTRICT,
    channel_code           TEXT NOT NULL
                           CHECK (channel_code IN ('bunjang', 'fruits', 'band', 'karrot', 'charan', 'joongna')),
    account_id             TEXT NOT NULL DEFAULT 'default',
    remote_listing_id      TEXT,
    remote_url             TEXT,
    listed_price_krw       INTEGER NOT NULL CHECK (listed_price_krw >= 0),
    listing_status         TEXT NOT NULL DEFAULT 'DRAFT'
                           CHECK (listing_status IN (
                               'DRAFT',
                               'RESERVED',
                               'ACTIVE',
                               'DELIST_QUEUED',
                               'DELISTED',
                               'SOLD_HERE',
                               'RECONCILE_REQUIRED'
                           )),
    channel_payload_json   TEXT NOT NULL DEFAULT '{}',
    last_synced_at         TEXT,
    published_at           TEXT,
    delisted_at            TEXT,
    error_detail           TEXT NOT NULL DEFAULT '',
    updated_at             TEXT NOT NULL,
    UNIQUE(sku_id, channel_code, account_id, remote_listing_id)
);

CREATE INDEX IF NOT EXISTS idx_listings_active_lookup
    ON channel_listings(sku_id, listing_status)
    WHERE listing_status IN ('RESERVED', 'ACTIVE', 'DELIST_QUEUED', 'RECONCILE_REQUIRED');
CREATE INDEX IF NOT EXISTS idx_listings_channel_sync
    ON channel_listings(channel_code, account_id, listing_status);

-- ============================================================================
-- 4. sku_events: Immutable Append-Only Event Sourcing Audit Log
-- ============================================================================
CREATE TABLE IF NOT EXISTS sku_events (
    event_seq              INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id               TEXT NOT NULL UNIQUE,
    sku_id                 TEXT NOT NULL REFERENCES skus(sku_id) ON DELETE RESTRICT,
    from_state             TEXT CHECK (
                               from_state IS NULL OR from_state IN (
                                   'SOURCED', 'PHOTOGRAPHED', 'ANALYZED',
                                   'LISTED', 'ROTATING', 'SOLD', 'LIQUIDATED'
                               )
                           ),
    to_state               TEXT NOT NULL CHECK (
                               to_state IN (
                                   'SOURCED', 'PHOTOGRAPHED', 'ANALYZED',
                                   'LISTED', 'ROTATING', 'SOLD', 'LIQUIDATED'
                               )
                           ),
    event_type             TEXT NOT NULL,
    actor                  TEXT NOT NULL,
    correlation_id         TEXT NOT NULL,
    payload_json           TEXT NOT NULL DEFAULT '{}',
    created_at             TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sku_events_sku_seq ON sku_events(sku_id, event_seq ASC);
CREATE INDEX IF NOT EXISTS idx_sku_events_correlation ON sku_events(correlation_id);

CREATE TRIGGER IF NOT EXISTS trg_sku_events_immutable_update
BEFORE UPDATE ON sku_events
BEGIN
    SELECT RAISE(ABORT, 'sku_events table is append-only immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_sku_events_immutable_delete
BEFORE DELETE ON sku_events
BEGIN
    SELECT RAISE(ABORT, 'sku_events table is append-only immutable');
END;

-- ============================================================================
-- 5. api_usage_log & ai_response_cache: Weekly $10 ($5 intake / $5 ops) Budget
-- ============================================================================
CREATE TABLE IF NOT EXISTS api_usage_log (
    usage_id               TEXT PRIMARY KEY,
    week_key_kst           TEXT NOT NULL,
    bucket                 TEXT NOT NULL CHECK (bucket IN ('intake', 'ops')),
    sku_id                 TEXT REFERENCES skus(sku_id) ON DELETE SET NULL,
    role                   TEXT NOT NULL,
    requested_model        TEXT NOT NULL,
    actual_model           TEXT,
    budget_mode            TEXT NOT NULL
                           CHECK (budget_mode IN ('CACHE_HIT', 'NORMAL', 'DEGRADED_80', 'BLOCKED_100')),
    settlement_status      TEXT NOT NULL
                           CHECK (settlement_status IN ('RESERVED', 'SETTLED', 'RELEASED')),
    cache_key              TEXT,
    prompt_tokens          INTEGER NOT NULL DEFAULT 0 CHECK (prompt_tokens >= 0),
    completion_tokens      INTEGER NOT NULL DEFAULT 0 CHECK (completion_tokens >= 0),
    reserved_micro_usd     INTEGER NOT NULL DEFAULT 0 CHECK (reserved_micro_usd >= 0),
    actual_micro_usd       INTEGER NOT NULL DEFAULT 0 CHECK (actual_micro_usd >= 0),
    latency_ms             INTEGER NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
    error_detail           TEXT NOT NULL DEFAULT '',
    created_at             TEXT NOT NULL,
    settled_at             TEXT
);

CREATE INDEX IF NOT EXISTS idx_api_usage_weekly_bucket
    ON api_usage_log(week_key_kst, bucket, settlement_status);

CREATE TABLE IF NOT EXISTS ai_response_cache (
    cache_key              TEXT PRIMARY KEY,
    role                   TEXT NOT NULL,
    model_id               TEXT NOT NULL,
    response_json          TEXT NOT NULL,
    hit_count              INTEGER NOT NULL DEFAULT 0,
    created_at             TEXT NOT NULL,
    last_hit_at            TEXT
);

-- ============================================================================
-- 6. band_rotation_state: 2-Account, 14-Day Rotation & Highest Bid State
-- ============================================================================
CREATE TABLE IF NOT EXISTS band_rotation_state (
    sku_id                 TEXT PRIMARY KEY REFERENCES skus(sku_id) ON DELETE RESTRICT,
    rotation_status        TEXT NOT NULL DEFAULT 'ELIGIBLE'
                           CHECK (rotation_status IN ('ELIGIBLE', 'SCHEDULED', 'SOLD', 'EXPIRED_14D', 'PAUSED')),
    next_account_slot      TEXT NOT NULL DEFAULT 'default'
                           CHECK (next_account_slot IN ('default', 'slot2')),
    exposure_count         INTEGER NOT NULL DEFAULT 0 CHECK (exposure_count >= 0),
    first_posted_at        TEXT,
    last_posted_at         TEXT,
    cooldown_until_kst     TEXT,
    expires_at_kst         TEXT,
    band_body_text         TEXT NOT NULL DEFAULT '',
    highest_bid_krw        INTEGER CHECK (highest_bid_krw IS NULL OR highest_bid_krw >= 0),
    winning_bidder_name    TEXT,
    winning_comment_text   TEXT,
    winning_post_url       TEXT,
    last_scanned_at        TEXT,
    updated_at             TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_band_rotation_schedule
    ON band_rotation_state(rotation_status, exposure_count ASC, last_posted_at ASC);
CREATE INDEX IF NOT EXISTS idx_band_rotation_expiry
    ON band_rotation_state(expires_at_kst)
    WHERE rotation_status IN ('ELIGIBLE', 'SCHEDULED');

-- ============================================================================
-- 7. sku_embeddings: Local GPU SigLIP Visual RAG Vectors (Survives 30d Archive)
-- ============================================================================
CREATE TABLE IF NOT EXISTS sku_embeddings (
    sku_id                 TEXT PRIMARY KEY REFERENCES skus(sku_id) ON DELETE RESTRICT,
    model_id               TEXT NOT NULL,
    vector_dim             INTEGER NOT NULL DEFAULT 1152 CHECK (vector_dim > 0),
    front_embedding_f16    BLOB NOT NULL,
    tag_embedding_f16      BLOB,
    micro_thumb_webp       BLOB,
    created_at             TEXT NOT NULL
);

-- ============================================================================
-- 8. outbox_jobs: Persistent Cross-Channel Delist & Async Command Queue
-- ============================================================================
CREATE TABLE IF NOT EXISTS outbox_jobs (
    job_id                 TEXT PRIMARY KEY,
    idempotency_key        TEXT NOT NULL UNIQUE,
    job_type               TEXT NOT NULL
                           CHECK (job_type IN ('PUBLISH', 'UPDATE_PRICE', 'DELIST', 'LIQUIDATE_DELIST')),
    priority               INTEGER NOT NULL DEFAULT 100,
    sku_id                 TEXT NOT NULL REFERENCES skus(sku_id) ON DELETE RESTRICT,
    listing_id             TEXT REFERENCES channel_listings(listing_id) ON DELETE RESTRICT,
    channel_code           TEXT NOT NULL
                           CHECK (channel_code IN ('bunjang', 'fruits', 'band', 'karrot', 'charan', 'joongna')),
    account_id             TEXT NOT NULL DEFAULT 'default',
    payload_json           TEXT NOT NULL DEFAULT '{}',
    status                 TEXT NOT NULL DEFAULT 'PENDING'
                           CHECK (status IN ('PENDING', 'IN_FLIGHT', 'DONE', 'RECONCILE_REQUIRED', 'DEAD')),
    attempt_count          INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    available_at           TEXT NOT NULL,
    lease_expires_at       TEXT,
    locked_by              TEXT,
    last_error             TEXT NOT NULL DEFAULT '',
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outbox_dispatch
    ON outbox_jobs(status, priority ASC, available_at ASC)
    WHERE status = 'PENDING';
CREATE INDEX IF NOT EXISTS idx_outbox_stale_leases
    ON outbox_jobs(status, lease_expires_at)
    WHERE status = 'IN_FLIGHT';

-- ============================================================================
-- 9. scheduler_checkpoints: 17:00~23:00 Wake Catch-Up & Sleep-Resilient Ledger
-- ============================================================================
CREATE TABLE IF NOT EXISTS scheduler_checkpoints (
    task_key               TEXT PRIMARY KEY,
    last_planned_for_date  TEXT,
    last_started_at        TEXT,
    last_succeeded_at      TEXT,
    last_wake_epoch_id     TEXT,
    status                 TEXT NOT NULL DEFAULT 'IDLE'
                           CHECK (status IN ('IDLE', 'RUNNING', 'SUCCEEDED', 'INTERRUPTED_BY_SLEEP', 'FAILED')),
    detail_json            TEXT NOT NULL DEFAULT '{}',
    updated_at             TEXT NOT NULL
);
