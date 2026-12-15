"""Unit tests for PR-108: Damine & Band cross-machine media resolution and backfill."""

from __future__ import annotations

from pathlib import Path

from nnos.hub.media_proxy import resolve_safe_media_path


def test_resolve_safe_media_path_matches_sanitized_korean_and_space_filenames(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data_damine"
    vault = root / "media_vault"
    vault.mkdir(parents=True)
    # Uploaded by sync_upload_media with ASCII sanitization
    saved = vault / "KakaoTalk_20261201_1_.jpg"
    saved.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")

    # Original DB path from Main PC D: drive with spaces/parens/Korean
    raw_db_path = r"D:\원본사진\다미네\KakaoTalk_20261201 (1).jpg"
    resolved = resolve_safe_media_path(raw_db_path, [root])
    assert resolved == saved.resolve()


def test_resolve_safe_media_path_finds_band_backup_in_media_vault(tmp_path: Path) -> None:
    root = tmp_path / "data_damine"
    vault = root / "media_vault"
    vault.mkdir(parents=True)
    saved = vault / "band_post_9981.jpg"
    saved.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")

    raw_db_path = r"D:\OS\data_damine\band_backup\band_post_9981.jpg"
    resolved = resolve_safe_media_path(raw_db_path, [root])
    assert resolved == saved.resolve()
