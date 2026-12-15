"""PR-103 unit tests: automatic media_vault backfill, persistent cursors, and BOM/path fixes."""

from __future__ import annotations

import base64
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from PIL import Image

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.sync_client import WorkstationSyncCoordinator


def _make_fake_db(db_path: Path, media_rows: list[tuple[str, str]]) -> object:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE sku_media ("
        "sku_id TEXT, original_path TEXT, studio_path TEXT, created_at TEXT)"
    )
    for idx, (sku_id, orig) in enumerate(media_rows):
        conn.execute(
            "INSERT INTO sku_media VALUES (?, ?, NULL, ?)",
            (sku_id, orig, f"2026-12-15T09:00:0{idx}+09:00"),
        )
    conn.commit()
    conn.close()

    class _FakeDb:
        @contextmanager
        def read_connection(self):
            c = sqlite3.connect(str(db_path))
            c.row_factory = sqlite3.Row
            try:
                yield c
            finally:
                c.close()

    return _FakeDb()


def test_daemon_sync_check_missing_and_media_vault_upload(tmp_path: Path) -> None:
    app_root = tmp_path / "laptop_data"
    vault = app_root / "media_vault"
    vault.mkdir(parents=True)
    existing = vault / "already_there.jpg"
    Image.new("RGB", (8, 8), color=(1, 2, 3)).save(existing, format="JPEG")

    rt = SimpleNamespace(storage=SimpleNamespace(app_root=app_root), db=MagicMock())
    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": rt}, engines={"ninety_nine": MagicMock()})

    res = daemon.sync_check_missing_media(
        "ninety_nine",
        ["already_there.jpg", "missing_one.jpg", "bad.exe"],
    )
    assert res["missing"] == ["missing_one.jpg"]
    assert res["existing_count"] == 1
    assert res["missing_count"] == 1

    raw = existing.read_bytes()
    up = daemon.sync_upload_media(
        "ninety_nine",
        sku_id="SKU-1",
        filename="missing_one.jpg",
        content_b64=base64.b64encode(raw).decode("ascii"),
        target_folder="media_vault",
    )
    assert up["backfilled"] is True
    assert (vault / "missing_one.jpg").is_file()


def test_coordinator_persists_cursors_and_backfills_missing_media(tmp_path: Path) -> None:
    src_vault = tmp_path / "main_vault"
    src_vault.mkdir()
    img1 = src_vault / "a1.jpg"
    img2 = src_vault / "b2.jpg"
    Image.new("RGB", (8, 8), color=(10, 20, 30)).save(img1, format="JPEG")
    Image.new("RGB", (8, 8), color=(40, 50, 60)).save(img2, format="JPEG")

    db = _make_fake_db(tmp_path / "main.sqlite3", [("SKU-1", str(img1)), ("SKU-2", str(img2))])
    state_file = tmp_path / "hub_sync_state.json"
    state_file.write_text(
        json.dumps({"push_cursors": {"ninety_nine": "2026-12-14T00:00:00+09:00"}}),
        encoding="utf-8",
    )

    client = MagicMock()
    client.check_missing_media.return_value = ["b2.jpg"]
    coord = WorkstationSyncCoordinator(
        client,
        store_dbs={"ninety_nine": db},
        state_path=state_file,
        backfill_batch_size=5,
    )
    assert coord._push_cursors["ninety_nine"] == "2026-12-14T00:00:00+09:00"

    uploaded, remaining = coord.backfill_media_batch("ninety_nine")
    assert uploaded == 1
    assert remaining == 0
    client.push_media_file.assert_called_once()
    _, kwargs = client.push_media_file.call_args
    assert kwargs["target_folder"] == "media_vault"
    assert Path(kwargs["file_path"]).name == "b2.jpg"


def test_login_hub_sessions_ps1_has_utf8_bom_and_no_hardcoded_d_drive() -> None:
    repo = Path(__file__).resolve().parents[2]
    assert (repo / "scripts/login_hub_sessions.ps1").read_bytes().startswith(b"\xef\xbb\xbf")
    bml_text = (repo / "src/nnos/intelligence/band_market_learner.py").read_text(encoding="utf-8")
    assert r'Path(r"D:\OS\data\band_learning_thumbs")' not in bml_text
    assert 'version = "2.5.0"' in (repo / "pyproject.toml").read_text(encoding="utf-8")
