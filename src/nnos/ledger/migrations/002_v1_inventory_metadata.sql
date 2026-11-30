-- Retain legacy-only Band fields without weakening the normalized v2 rotation state.
ALTER TABLE band_rotation_state
    ADD COLUMN legacy_status TEXT;

ALTER TABLE band_rotation_state
    ADD COLUMN post_urls_json TEXT NOT NULL DEFAULT '[]';
