"""PR-192: Server Hub performance overhaul + ninety-nine-vintage mobile UX/HUD port."""

from __future__ import annotations

import inspect
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from nnos.hub.api_server import _StoreSnapshotCache
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.media_proxy import (
    clear_media_cache,
    fetch_and_cache_remote_image,
    render_media_bytes,
)

WEB_ROOT = Path(__file__).resolve().parents[1] / "src" / "nnos" / "hub" / "web"


def test_snapshot_cache_single_flight_and_selective_media_invalidation() -> None:
    cache = _StoreSnapshotCache()
    calls = {"count": 0}
    gate = threading.Barrier(4)

    def slow_loader() -> dict[str, int]:
        calls["count"] += 1
        time.sleep(0.05)
        return {"ok": calls["count"]}

    results: list[dict[str, int]] = []

    def worker() -> None:
        gate.wait()
        results.append(cache.get_or_compute("ninety_nine", "live-ops", 10.0, slow_loader))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert calls["count"] == 1
    assert len(results) == 4
    assert all(r == {"ok": 1} for r in results)

    # Populate mission-control too, then emit media_synced -> only live-ops should invalidate
    cache.get_or_compute("ninety_nine", "mission-control", 10.0, lambda: {"mc": 1})
    cache.on_event(SimpleNamespace(event_type="media_synced", store_id="ninety_nine"))
    assert ("ninety_nine", "live-ops") not in cache._entries
    assert ("ninety_nine", "mission-control") in cache._entries


def test_band_probe_cache_skips_redundant_cdp_calls() -> None:
    probe_calls = {"count": 0}

    def fake_open(channel: str, action: str) -> str:
        probe_calls["count"] += 1
        return f"로그인됨 ({action})"

    rt = SimpleNamespace(
        db=SimpleNamespace(),
        open_channel_login=fake_open,
    )
    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.RLock()
    daemon._band_probe_cache = {}
    daemon._band_probe_refreshing = set()

    first = daemon._probe_band_accounts(rt, store_id="ninety_nine", ttl_sec=30.0)
    second = daemon._probe_band_accounts(rt, store_id="ninety_nine", ttl_sec=30.0)
    assert len(first) == 2
    assert first[0]["connected"] is True
    assert second == first
    # Only 2 calls (default + slot2) on cold start, 0 calls on warm hit
    assert probe_calls["count"] == 2


def test_media_inventory_count_cache_avoids_repeated_rglob(tmp_path: Path) -> None:
    vault = tmp_path / "media_vault"
    synced = tmp_path / "synced_media" / "sub"
    hub_dir = vault / "hub_fetched"
    vault.mkdir(parents=True)
    synced.mkdir(parents=True)
    hub_dir.mkdir(parents=True)
    (vault / "a.jpg").write_bytes(b"1")
    (synced / "b.jpg").write_bytes(b"2")
    (hub_dir / "c.jpg").write_bytes(b"3")

    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.RLock()
    daemon._media_count_cache = {}
    daemon._media_count_refreshing = set()

    first = daemon._get_cached_media_inventory_counts("ninety_nine", [tmp_path], ttl_sec=90.0)
    assert first["main_pc_vault_files"] == 2
    assert first["hub_fetched_files"] == 1

    # Add a new file; within 90s TTL it should return cached count without re-walking NTFS
    (synced / "d.jpg").write_bytes(b"4")
    second = daemon._get_cached_media_inventory_counts("ninety_nine", [tmp_path], ttl_sec=90.0)
    assert second["main_pc_vault_files"] == 2


def test_media_proxy_webp_negotiation_and_timeout(tmp_path: Path) -> None:
    clear_media_cache()
    src = tmp_path / "sample.png"
    Image.new("RGB", (600, 600), color=(40, 120, 200)).save(src, format="PNG")
    cache_dir = tmp_path / ".thumb_cache"

    jpg_bytes, jpg_mime = render_media_bytes(
        src, size="thumb", cache_dir=cache_dir, prefer_webp=False
    )
    assert jpg_mime == "image/jpeg"
    assert len(jpg_bytes) > 0

    webp_bytes, webp_mime = render_media_bytes(
        src, size="thumb", cache_dir=cache_dir, prefer_webp=True
    )
    assert webp_mime in {"image/webp", "image/jpeg"}
    assert len(webp_bytes) > 0

    sig = inspect.signature(fetch_and_cache_remote_image)
    assert sig.parameters["timeout_sec"].default == 5.0


def test_web_performance_and_mobile_ux_assets_without_simple_mode() -> None:
    admin_js = (WEB_ROOT / "admin" / "app.js").read_text(encoding="utf-8")
    pickup_js = (WEB_ROOT / "pickup" / "app.js").read_text(encoding="utf-8")
    api_js = (WEB_ROOT / "shared" / "api.js").read_text(encoding="utf-8")
    sheet_js = (WEB_ROOT / "shared" / "sheet.js").read_text(encoding="utf-8")
    lightbox_js = (WEB_ROOT / "shared" / "lightbox.js").read_text(encoding="utf-8")
    hud_js = (WEB_ROOT / "shared" / "hud.js").read_text(encoding="utf-8")
    pwa_js = (WEB_ROOT / "shared" / "pwa.js").read_text(encoding="utf-8")
    layout_css = (WEB_ROOT / "shared" / "layout.css").read_text(encoding="utf-8")
    sw_js = (WEB_ROOT / "sw.js").read_text(encoding="utf-8")

    # Performance & SWR
    assert "}, 15000);" in admin_js
    assert "state.liveOpsInFlight" in admin_js
    assert "client.apiFetchCached(mcPath, reqOpts)" in admin_js
    assert 'fetchpriority="high"' in admin_js
    assert "startBuildVersionWatch" in api_js
    assert "startBuildVersionWatch" in admin_js
    assert "startBuildVersionWatch" in pickup_js

    # Mobile UX / HUD ports (NO simple-mode)
    assert "export function lockBodyScroll()" in sheet_js
    assert "SHEET_EXIT_MS = 180" in sheet_js
    assert ".lb-backdrop.open" in sheet_js
    assert 'import { lockBodyScroll } from "/shared/sheet.js";' in lightbox_js
    assert "toast-action-btn" in hud_js
    assert "toast-close-btn" in hud_js
    assert "com.android.chrome" in pwa_js
    assert "word-break: keep-all;" in layout_css
    assert "prefers-reduced-motion: reduce" in layout_css
    assert ".mobile-detail-cta" in layout_css
    assert ".nav-live-dot" in layout_css
    assert "simple-mode" not in layout_css
    assert 'SHELL_CACHE = "nnos-shell-v4-' in sw_js
