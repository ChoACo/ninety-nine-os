"""PR-142: Band incremental photo pipeline fix, DB backfill & instant OS SSE disconnect."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.ledger.hub_sync_repo import backfill_band_ledger_photos_from_market_posts

REPO_ROOT = Path(__file__).resolve().parents[1]


class _BandPhotoDb:
    def __init__(self, path: Path) -> None:
        self._path = path
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE band_ledger_posts (
                band_pid TEXT PRIMARY KEY,
                post_url TEXT,
                thumbnail_path TEXT DEFAULT '',
                photo_urls_json TEXT DEFAULT '[]'
            );
            CREATE TABLE band_market_posts (
                post_uid TEXT PRIMARY KEY,
                post_url TEXT,
                thumbnail_path TEXT DEFAULT '',
                photo_urls_json TEXT DEFAULT '[]'
            );
            """
        )
        conn.commit()
        conn.close()

    @contextmanager
    def write_transaction(self):
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def read_connection(self):
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


def test_backfill_band_ledger_photos_from_market_posts(tmp_path: Path) -> None:
    db = _BandPhotoDb(tmp_path / "band.db")
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO band_ledger_posts VALUES "
            "('104999', 'https://band.us/band/72376285/post/104999', '', '[]');"
        )
        conn.execute(
            "INSERT INTO band_ledger_posts VALUES "
            "('104888', 'https://band.us/band/72376285/post/104888', '/keep/me.jpg', '[\"https://a/1.jpg\"]');"
        )
        conn.execute(
            "INSERT INTO band_market_posts VALUES "
            "('uid-104999', 'https://band.us/band/72376285/post/104999', "
            "'/vault/thumb_104999.jpg', '[\"https://cdn.band.us/104999.jpg\"]');"
        )
        conn.execute(
            "INSERT INTO band_market_posts VALUES "
            "('uid-104888', 'https://band.us/band/72376285/post/104888', "
            "'/other.jpg', '[\"https://other/1.jpg\"]');"
        )

    restored = backfill_band_ledger_photos_from_market_posts(db)
    assert restored == 1

    with db.read_connection() as conn:
        r1 = conn.execute(
            "SELECT thumbnail_path, photo_urls_json FROM band_ledger_posts WHERE band_pid='104999';"
        ).fetchone()
        assert r1["thumbnail_path"] == "/vault/thumb_104999.jpg"
        assert "https://cdn.band.us/104999.jpg" in r1["photo_urls_json"]

        r2 = conn.execute(
            "SELECT thumbnail_path FROM band_ledger_posts WHERE band_pid='104888';"
        ).fetchone()
        assert r2["thumbnail_path"] == "/keep/me.jpg"


def test_instant_offline_when_main_pc_sse_closes(tmp_path: Path) -> None:
    db = _BandPhotoDb(tmp_path / "band.db")
    runtime = SimpleNamespace(
        db=db,
        storage=SimpleNamespace(app_root=tmp_path),
        open_channel_login=lambda _ch, _act: "로그인됨",
    )
    stub_engine = SimpleNamespace(
        telemetry_status=lambda: {
            "state": "IDLE",
            "active_label": "",
            "last_summary": "",
            "paused": False,
        },
        recent_activity=lambda limit=12: [],
    )
    d = HeadlessHubDaemon(runtimes={"ninety_nine": runtime}, engines={"ninety_nine": stub_engine})
    d.set_workstation_sse_delta(+1)
    assert d.get_live_ops_status("ninety_nine")["workstation"]["connected"] is True

    # Immediately after SSE closes (0 seconds ago!), connected MUST flip to False right away.
    d.set_workstation_sse_delta(-1)
    snap = d.get_live_ops_status("ninety_nine")
    assert snap["workstation"]["connected"] is False
    assert "오프라인" in snap["workstation"]["mode_label"]


def test_band_scan_pipeline_forwards_photo_fields() -> None:
    cf_src = (REPO_ROOT / "src" / "nnos" / "services" / "cashflow_service.py").read_text(
        encoding="utf-8"
    )
    assert '"thumbnail_path": str(post.thumbnail_path or "")' in cf_src
    assert '"photo_urls": tuple(' in cf_src

    bls_src = (REPO_ROOT / "src" / "nnos" / "services" / "band_ledger_service.py").read_text(
        encoding="utf-8"
    )
    assert 'thumbnail_path=str(row.get("thumbnail_path") or "")' in bls_src
    assert "backfill_band_ledger_photos_from_market_posts(self.db)" in bls_src

    bs_src = (REPO_ROOT / "src" / "nnos" / "bootstrap.py").read_text(encoding="utf-8")
    assert "cleanup_ghost_bunjang_sold_skus(db)" in bs_src
    assert "backfill_band_ledger_photos_from_market_posts(db)" in bs_src
