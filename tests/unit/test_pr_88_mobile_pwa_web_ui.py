"""PR-88: Verify Mobile PWA static routes (/, /manifest.json, /icon.svg) & API auth boundary."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from nnos.hub import EmbeddedMobileHubBridge
from nnos.hub.web import load_web_asset
from nnos.ledger.connection import LedgerDatabase


class _StubEngine:
    _gears = ()

    def telemetry_status(self) -> dict[str, object]:
        return {"state": "IDLE"}

    def recent_activity(self, *, limit: int = 10) -> list[dict[str, object]]:
        return []


def test_load_web_asset_whitelist() -> None:
    for route, expected_ct in (
        ("/", "text/html"),
        ("/index.html", "text/html"),
        ("/manifest.json", "application/manifest+json"),
        ("/icon.svg", "image/svg+xml"),
    ):
        asset = load_web_asset(route)
        assert asset is not None
        raw, content_type = asset
        assert len(raw) > 50
        assert expected_ct in content_type
    assert load_web_asset("/../daemon.py") is None


def test_mobile_pwa_routes_served_while_api_remains_protected(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "pr88.sqlite3")
    db.migrate()
    runtime = SimpleNamespace(db=db)
    bridge = EmbeddedMobileHubBridge(host="127.0.0.1", port=0, api_token="pr88-token")
    try:
        addr = bridge.register_store("ninety_nine", runtime, engine=_StubEngine())
        assert addr is not None
        base = f"http://{addr[0]}:{addr[1]}"

        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "99 OS" in html
            assert "/manifest.json" in html

        with urllib.request.urlopen(f"{base}/manifest.json", timeout=5) as resp:
            assert resp.status == 200
            manifest = json.loads(resp.read().decode("utf-8"))
            assert manifest["display"] == "standalone"
            assert manifest["short_name"] == "99 OS"

        with urllib.request.urlopen(f"{base}/icon.svg", timeout=5) as resp:
            assert resp.status == 200
            svg = resp.read().decode("utf-8")
            assert "<svg" in svg

        # API endpoints still require valid bearer/query token
        try:
            urllib.request.urlopen(f"{base}/api/stores", timeout=5)
            raise AssertionError("Expected 401 Unauthorized without token")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401
    finally:
        bridge.stop()
        db.close()
