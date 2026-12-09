CREATE TABLE IF NOT EXISTS band_market_posts (
    post_uid          TEXT PRIMARY KEY,
    band_id           TEXT NOT NULL DEFAULT '',
    account_id        TEXT NOT NULL DEFAULT '',
    is_own_post       INTEGER NOT NULL DEFAULT 0 CHECK (is_own_post IN (0, 1)),
    post_url          TEXT NOT NULL,
    posted_at         TEXT NOT NULL,
    body_text         TEXT NOT NULL DEFAULT '',
    brand             TEXT NOT NULL DEFAULT '',
    size              TEXT NOT NULL DEFAULT '',
    gender_target     TEXT NOT NULL DEFAULT 'UNISEX'
                      CHECK (gender_target IN ('MEN', 'WOMEN', 'KIDS', 'UNISEX')),
    category          TEXT NOT NULL DEFAULT '기타',
    list_price_krw    INTEGER NOT NULL DEFAULT 0,
    comment_count     INTEGER NOT NULL DEFAULT 0,
    comments_summary  TEXT NOT NULL DEFAULT '',
    is_sold           INTEGER NOT NULL DEFAULT 0 CHECK (is_sold IN (0, 1)),
    sold_price_krw    INTEGER,
    unsold_reason     TEXT NOT NULL DEFAULT '',
    thumbnail_path    TEXT NOT NULL DEFAULT '',
    visual_embedding  BLOB,
    embedding_dim     INTEGER NOT NULL DEFAULT 0,
    scraped_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_band_posts_posted_at
    ON band_market_posts(posted_at DESC);

CREATE INDEX IF NOT EXISTS idx_band_posts_sold_cat
    ON band_market_posts(is_sold, gender_target, category, brand);

CREATE TABLE IF NOT EXISTS band_learning_runs (
    run_id         TEXT PRIMARY KEY,
    scope          TEXT NOT NULL CHECK (scope IN ('FEED_60D', 'MY_POSTS_30D')),
    total_scanned  INTEGER NOT NULL DEFAULT 0,
    sold_count     INTEGER NOT NULL DEFAULT 0,
    unsold_count   INTEGER NOT NULL DEFAULT 0,
    started_at     TEXT NOT NULL,
    finished_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_band_learning_runs_finished_at
    ON band_learning_runs(finished_at DESC);
