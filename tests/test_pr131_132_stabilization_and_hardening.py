"""Regression tests for PR-131 + PR-132 (Main PC stabilization, Hub hardening, WebApp security)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

from nnos.hub.self_update import _VERIFY_FILES, _VERIFY_IMPORT_SNIPPET
from nnos.hub.sync_client import RemoteHubSyncClient
from nnos.ledger.backup_verifier import verify_sqlite_backup

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_sync_client_remote_self_update_does_not_mutate_shared_timeout() -> None:
    client = RemoteHubSyncClient("https://example.invalid", api_token="tok", timeout_sec=15.0)
    captured: dict[str, object] = {}

    def fake_request_json(
        method: str,
        path: str,
        body: dict[str, object] | None = None,
        *,
        timeout_sec: float | None = None,
    ) -> dict[str, object]:
        captured["method"] = method
        captured["path"] = path
        captured["body"] = body
        captured["timeout_sec"] = timeout_sec
        assert client.timeout_sec == 15.0
        return {"ok": True}

    with patch.object(client, "_request_json", side_effect=fake_request_json):
        res = client.trigger_remote_self_update(force_restart=True)

    assert res == {"ok": True}
    assert client.timeout_sec == 15.0
    assert captured["timeout_sec"] == 60.0
    assert captured["path"] == "/api/hub/self-update"


def test_self_update_verify_files_cover_event_bus_and_mobile_repos() -> None:
    required = {
        "src/nnos/hub/event_bus.py",
        "src/nnos/hub/embedded_bridge.py",
        "src/nnos/ledger/mobile_band_repo.py",
        "src/nnos/ledger/mobile_pickup_repo.py",
        "src/nnos/ledger/mobile_rotation_repo.py",
    }
    assert required.issubset(set(_VERIFY_FILES))
    for mod in (
        "nnos.hub.event_bus",
        "nnos.hub.embedded_bridge",
        "nnos.ledger.mobile_band_repo",
        "nnos.ledger.mobile_pickup_repo",
        "nnos.ledger.mobile_rotation_repo",
    ):
        assert mod in _VERIFY_IMPORT_SNIPPET


def test_backup_verifier_checks_foreign_keys(tmp_path: Path) -> None:
    good_db = tmp_path / "good.sqlite3"
    conn = sqlite3.connect(good_db)
    conn.execute("CREATE TABLE skus (id TEXT PRIMARY KEY);")
    conn.execute(
        "CREATE TABLE sku_media (id INTEGER PRIMARY KEY, sku_id TEXT REFERENCES skus(id));"
    )
    conn.execute("INSERT INTO skus VALUES ('s1');")
    conn.execute("INSERT INTO sku_media VALUES (1, 's1');")
    conn.commit()
    conn.close()

    ok_res = verify_sqlite_backup(good_db)
    assert ok_res["ok"] is True
    assert ok_res["foreign_key_ok"] is True
    assert ok_res["foreign_key_issues"] == 0

    bad_db = tmp_path / "bad_fk.sqlite3"
    conn = sqlite3.connect(bad_db)
    conn.execute("PRAGMA foreign_keys = OFF;")
    conn.execute("CREATE TABLE skus (id TEXT PRIMARY KEY);")
    conn.execute(
        "CREATE TABLE sku_media (id INTEGER PRIMARY KEY, sku_id TEXT REFERENCES skus(id));"
    )
    conn.execute("INSERT INTO sku_media VALUES (1, 'missing_sku');")
    conn.commit()
    conn.close()

    bad_res = verify_sqlite_backup(bad_db)
    assert bad_res["ok"] is False
    assert bad_res["foreign_key_ok"] is False
    assert bad_res["foreign_key_issues"] == 1


def test_hud_app_telemetry_throttle_and_remote_hub_guard() -> None:
    app_src = (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")
    assert "def _refresh_telemetry(self, *, force: bool = False)" in app_src
    assert "_inactive_telemetry_ticks" in app_src
    expected_guard = (
        'if store_secrets.get("remote_hub_enabled") == "true" '
        'and mobile_flag != "true":'
    )
    assert expected_guard in app_src
    # Ensure redundant singleShot was removed from _refresh_telemetry
    fn_start = app_src.index("def _refresh_telemetry(")
    fn_end = app_src.index("def _bulk_work_running(")
    assert "singleShot" not in app_src[fn_start:fn_end]


def test_webapp_sw_cache_key_admin_token_dom_and_manifest_icons() -> None:
    sw_src = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert 'const SHELL_CACHE = "nnos-shell-v4-' in sw_src
    assert '"/admin/app.js"' in sw_src
    assert '"/pickup/app.js"' in sw_src
    assert "function normalizedMediaCacheKey(" in sw_src
    assert 'clean.searchParams.delete("token");' in sw_src

    admin_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert 'data-token="' not in admin_js
    assert "const rawTokenById = new Map(tokens.map(" in admin_js

    manifest = json.loads(
        (REPO_ROOT / "src/nnos/hub/web/manifest.json").read_text(encoding="utf-8")
    )
    icon_srcs = {item["src"] for item in manifest["icons"]}
    assert "/icons/admin-192.png" in icon_srcs
    assert "/icons/admin-512.png" in icon_srcs
    assert "/icons/admin-maskable-512.png" in icon_srcs
