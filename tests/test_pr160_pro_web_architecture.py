"""PR-160: Pro web architecture (ETag/304/Gzip, event-invalidated cache, SWR & GPU scroll)."""

from __future__ import annotations

from pathlib import Path

from nnos.hub.api_server import _StoreSnapshotCache
from nnos.hub.event_bus import HubEventBus

ROOT = Path(__file__).resolve().parents[1]
API_PY = ROOT / "src" / "nnos" / "hub" / "api_server.py"
API_JS = ROOT / "src" / "nnos" / "hub" / "web" / "shared" / "api.js"
ADMIN_JS = ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "app.js"
PICKUP_JS = ROOT / "src" / "nnos" / "hub" / "web" / "pickup" / "app.js"
LAYOUT_CSS = ROOT / "src" / "nnos" / "hub" / "web" / "shared" / "layout.css"
SW_JS = ROOT / "src" / "nnos" / "hub" / "web" / "sw.js"


def test_pr160_event_bus_invalidates_store_snapshot_cache_immediately() -> None:
    bus = HubEventBus()
    cache = _StoreSnapshotCache()
    bus.add_listener(cache.on_event)

    calls = {"99": 0, "damine": 0}

    def load_99() -> dict[str, int]:
        calls["99"] += 1
        return {"v": calls["99"]}

    def load_damine() -> dict[str, int]:
        calls["damine"] += 1
        return {"v": calls["damine"]}

    assert cache.get_or_compute("99", "mission-control", 10.0, load_99) == {"v": 1}
    assert cache.get_or_compute("99", "mission-control", 10.0, load_99) == {"v": 1}
    assert cache.get_or_compute("damine", "mission-control", 10.0, load_damine) == {"v": 1}
    assert calls == {"99": 1, "damine": 1}

    # Mutating event on "99" invalidates only "99", keeping "damine" warm
    bus.publish("pickup_updated", "99", {"item_key": "k1"})
    assert cache.get_or_compute("99", "mission-control", 10.0, load_99) == {"v": 2}
    assert cache.get_or_compute("damine", "mission-control", 10.0, load_damine) == {"v": 1}
    assert calls == {"99": 2, "damine": 1}

    # Global event invalidates all stores
    bus.publish("ledger_changed", "all", {})
    assert cache.get_or_compute("damine", "mission-control", 10.0, load_damine) == {"v": 2}


def test_pr160_static_assets_etag_304_gzip_and_client_swr_layer() -> None:
    api_py = API_PY.read_text(encoding="utf-8")
    assert 'self.send_response(304)' in api_py
    assert 'self.send_header("ETag", etag)' in api_py
    assert 'self.send_header("Cache-Control", "public, no-cache")' in api_py
    assert "self._snapshot_cache = _StoreSnapshotCache()" in api_py

    api_js = API_JS.read_text(encoding="utf-8")
    assert "async function apiFetchCached(" in api_js
    assert "function prefetch(" in api_js
    assert "function invalidateCache(" in api_js

    admin_js = ADMIN_JS.read_text(encoding="utf-8")
    assert "client.prefetch(" in admin_js
    assert 'document.addEventListener("visibilitychange"' in admin_js
    assert 'decoding="async"' in admin_js

    pickup_js = PICKUP_JS.read_text(encoding="utf-8")
    assert "client.getCached(reqPath" in pickup_js
    assert "client.apiFetchCached(reqPath" in pickup_js
    assert 'document.addEventListener("visibilitychange"' in pickup_js
    assert 'decoding="async"' in pickup_js

    css = LAYOUT_CSS.read_text(encoding="utf-8")
    assert "touch-action: manipulation;" in css
    assert "content-visibility: auto;" in css

    sw = SW_JS.read_text(encoding="utf-8")
    assert 'SHELL_CACHE = "nnos-shell-v4-za"' in sw
