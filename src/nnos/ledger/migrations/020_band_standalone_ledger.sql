-- Standalone 1st-class Naver Band ledger (band_ledger_posts) and
-- OS-internal 1:1 cross-channel linking table (cross_channel_links).

CREATE TABLE IF NOT EXISTS band_ledger_posts (
    band_pid TEXT PRIMARY KEY,
    post_uid TEXT NOT NULL DEFAULT '',
    post_url TEXT NOT NULL UNIQUE,
    band_id TEXT NOT NULL DEFAULT '',
    account_id TEXT NOT NULL DEFAULT 'default',
    title TEXT NOT NULL DEFAULT '',
    body_text TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '기타',
    gender_target TEXT NOT NULL DEFAULT 'UNISEX',
    size TEXT NOT NULL DEFAULT 'Free',
    garment_season TEXT NOT NULL DEFAULT 'SPRING_FALL',
    market_tier TEXT NOT NULL DEFAULT 'MAINSTREAM',
    list_price_krw INTEGER NOT NULL DEFAULT 0,
    sold_price_krw INTEGER,
    post_status TEXT NOT NULL DEFAULT 'ACTIVE',
    comment_count INTEGER NOT NULL DEFAULT 0,
    winning_comment TEXT NOT NULL DEFAULT '',
    buyer_name TEXT NOT NULL DEFAULT '',
    comments_summary TEXT NOT NULL DEFAULT '',
    thumbnail_path TEXT NOT NULL DEFAULT '',
    photo_urls_json TEXT NOT NULL DEFAULT '[]',
    posted_at TEXT NOT NULL DEFAULT '',
    last_synced_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_band_ledger_posts_posted_at
    ON band_ledger_posts(posted_at DESC);

CREATE INDEX IF NOT EXISTS idx_band_ledger_posts_status_account
    ON band_ledger_posts(post_status, account_id);

CREATE TABLE IF NOT EXISTS cross_channel_links (
    link_id TEXT PRIMARY KEY,
    sku_id TEXT NOT NULL REFERENCES skus(sku_id),
    channel_code TEXT NOT NULL,
    remote_pid TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT 'default',
    remote_url TEXT NOT NULL DEFAULT '',
    match_status TEXT NOT NULL DEFAULT 'AUTO_HIGH',
    confidence REAL NOT NULL DEFAULT 0.0,
    match_rationale TEXT NOT NULL DEFAULT '',
    verified_at TEXT NOT NULL DEFAULT '',
    UNIQUE(channel_code, remote_pid)
);

CREATE INDEX IF NOT EXISTS idx_cross_channel_links_sku
    ON cross_channel_links(sku_id, channel_code);
