"""PR-138 tests: Hub autonomous media rotation, DevToolsActivePort CDP fix & revenue breakdown."""

from __future__ import annotations

import io
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from nnos.hub.media_proxy import fetch_and_cache_remote_image
from nnos.ledger.mobile_pickup_repo import list_sku_band_remote_urls

REPO_ROOT = Path(__file__).resolve().parents[1]


class _MiniDb:
    def __init__(self, path: Path) -> None:
        self._path = path
        with self.write_connection() as conn:
            conn.executescript(
                """
                CREATE TABLE skus (
                    sku_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE cross_channel_links (
                    sku_id TEXT NOT NULL,
                    channel_code TEXT NOT NULL,
                    remote_pid TEXT NOT NULL
                );
                CREATE TABLE band_ledger_posts (
                    band_pid TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    thumbnail_path TEXT NOT NULL DEFAULT '',
                    photo_urls_json TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                """
            )

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def _make_jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=(40, 160, 110)).save(buf, format="JPEG")
    return buf.getvalue()


def test_fetch_and_cache_remote_image_caches_locally(tmp_path: Path) -> None:
    jpeg = _make_jpeg_bytes()
    calls = {"n": 0}

    class _FakeResp:
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, _limit: int = -1) -> bytes:
            calls["n"] += 1
            return jpeg

    url = "https://coresos-phinf.pstatic.net/test_band_photo.jpg"
    cache_dir = tmp_path / "media_vault" / "hub_fetched"
    with patch("urllib.request.urlopen", return_value=_FakeResp()):
        first = fetch_and_cache_remote_image(url, cache_dir)
        second = fetch_and_cache_remote_image(url, cache_dir)

    assert first is not None and first.is_file()
    assert second == first
    # Second request hit disk cache with zero extra network fetches
    assert calls["n"] == 1


def test_list_sku_band_remote_urls_resolves_linked_and_title_fallback(tmp_path: Path) -> None:
    db = _MiniDb(tmp_path / "media.db")
    with db.write_connection() as conn:
        conn.execute("INSERT INTO skus (sku_id, title) VALUES ('sku_1', '폴로 니트 100호');")
        conn.execute(
            """
            INSERT INTO band_ledger_posts (
                band_pid, title, thumbnail_path, photo_urls_json, updated_at
            )
            VALUES ('bp_1', '폴로 니트 100호', '', ?, '2026-12-15T12:00:00+09:00');
            """,
            (json.dumps(["https://coresos-phinf.pstatic.net/polo.jpg"]),),
        )

    urls = list_sku_band_remote_urls(db, "sku_1")
    assert urls == ["https://coresos-phinf.pstatic.net/polo.jpg"]


def test_cdp_devtools_active_port_fallback_and_revenue_breakdown_ui() -> None:
    rl_src = (REPO_ROOT / "src/nnos/hub/band_remote_login.py").read_text(encoding="utf-8")
    assert 'Path(profile_dir) / "DevToolsActivePort"' in rl_src

    daemon_src = (REPO_ROOT / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    assert "fetch_and_cache_remote_image(" in daemon_src
    assert "list_sku_band_remote_urls(" in daemon_src

    admin_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert "번장 ${formatKrw(bj.sold_30d_revenue_krw || 0)}" in admin_js
    assert "밴드 ${formatKrw(bd.sold_30d_revenue_krw || 0)}" in admin_js

    sw_js = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert 'const SHELL_CACHE = "nnos-shell-v4-m";' in sw_js
