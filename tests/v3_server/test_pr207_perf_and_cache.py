"""PR-207 responsiveness, media-check contract, SSE heartbeat, and cache headers."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.event_bus import HubEventBus
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.routers.admin import diagnostics as diagnostics_router
from nnos.v3_server.routers.pwa.band import router as band_router
from nnos.v3_server.routers.pwa.events import router as pwa_events_router
from nnos.v3_server.routers.pwa.media import router as media_router
from nnos.v3_server.routers.pwa.mission_control import router as mission_router
from nnos.v3_server.routers.webapp import router as webapp_router
from nnos.v3_server.security import verify_admin_token, verify_any_token


class _SlowReadDaemon:
    def __init__(self) -> None:
        self.band_accounts_ready = threading.Event()
        self.media_filenames: list[str] = []
        self.account_refreshes: list[bool] = []

    def get_band_accounts(self, store_id: str, *, refresh: bool = False) -> dict[str, Any]:
        self.account_refreshes.append(refresh)

        def _finish_probe() -> None:
            time.sleep(0.35)
            self.band_accounts_ready.set()

        threading.Thread(target=_finish_probe, daemon=True).start()
        return {
            "store_id": store_id,
            "status": "warming",
            "accounts": [{"account_id": "default", "status": "warming"}],
        }

    def get_band_overview(self, store_id: str, *, limit: int = 40) -> dict[str, Any]:
        time.sleep(0.35)
        return {"store_id": store_id, "status": "ready", "limit": limit}

    def get_live_ops_status(self, store_id: str) -> dict[str, Any]:
        time.sleep(0.35)
        return {"store_id": store_id, "status": "ready", "channels": {}}

    def sync_check_missing_media(
        self, store_id: str, filenames: list[str]
    ) -> dict[str, Any]:
        self.media_filenames = filenames
        return {
            "store_id": store_id,
            "missing": list(filenames),
            "missing_count": len(filenames),
            "existing_count": 0,
        }


def _test_app(daemon: _SlowReadDaemon, bus: HubEventBus) -> FastAPI:
    app = FastAPI()
    app.include_router(band_router)
    app.include_router(mission_router)
    app.include_router(diagnostics_router.router)
    app.include_router(media_router)
    app.include_router(pwa_events_router)
    app.include_router(webapp_router)
    app.state.settings = SimpleNamespace(env="production", stores={"perf-store": {}})
    app.state.daemon_bridge = SimpleNamespace(is_attached=True, daemon=daemon)
    app.state.event_bus = bus
    app.dependency_overrides[verify_admin_token] = lambda: None
    app.dependency_overrides[verify_any_token] = lambda: None
    return app


def test_slow_read_apis_return_warming_and_refresh_in_background(monkeypatch) -> None:
    cache = get_hub_cache()
    cache.invalidate("")
    daemon = _SlowReadDaemon()
    bus = HubEventBus()
    app = _test_app(daemon, bus)

    def slow_diagnostics(_request):
        time.sleep(0.35)
        return {"ok": True, "status": "ready"}

    monkeypatch.setattr(diagnostics_router, "_compute_fast_diagnostics", slow_diagnostics)
    routes = (
        "/api/stores/perf-store/band/accounts",
        "/api/stores/perf-store/band/overview",
        "/api/stores/perf-store/live-ops",
        "/api/hub/diagnostics",
    )
    with bus.subscribe() as events, TestClient(app) as client:
        responses = []
        for path in routes:
            started = time.perf_counter()
            response = client.get(path, params={"refresh": "1"})
            elapsed = time.perf_counter() - started
            assert response.status_code == 200
            assert elapsed < 0.25
            responses.append(response.json())

        assert responses[0]["status"] == "warming"
        assert responses[1]["status"] == "warming"
        assert responses[2]["status"] == "warming"
        assert responses[3]["status"] == "warming"
        assert daemon.account_refreshes == [True]

        completed: set[str] = set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and len(completed) < 3:
            try:
                event = events.get(timeout=0.1)
            except Exception:
                continue
            assert event.event_type != "ledger_changed"
            if event.event_type == "cache_warmed":
                completed.add(str(event.payload.get("action") or ""))
        assert {
            "band_overview_refreshed",
            "live_ops_refreshed",
            "diagnostics_refreshed",
        }.issubset(completed)
        assert daemon.band_accounts_ready.wait(timeout=1.0)
        assert client.get(routes[1]).json()["status"] == "ready"
        assert client.get(routes[2]).json()["status"] == "ready"
        assert client.get(routes[3]).json()["status"] == "ready"


def test_real_band_account_probe_is_nonblocking_on_cold_start() -> None:
    started = threading.Event()
    release = threading.Event()

    class SlowRuntime:
        def open_channel_login(self, _channel: str, _command: str) -> str:
            started.set()
            release.wait(timeout=2.0)
            return "로그인됨"

    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.RLock()
    daemon._runtimes = {"probe-store": SlowRuntime()}
    daemon._band_probe_cache = {}
    daemon._band_probe_refreshing = set()
    daemon._event_bus = HubEventBus()

    before = time.perf_counter()
    snapshot = daemon.get_band_accounts("probe-store")
    elapsed = time.perf_counter() - before
    assert elapsed < 0.05
    assert snapshot["status"] == "warming"
    assert started.wait(timeout=1.0)
    release.set()

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and "probe-store" not in daemon._band_probe_cache:
        time.sleep(0.01)
    ready = daemon.get_band_accounts("probe-store")
    assert ready["status"] == "ready"
    assert all(account["connected"] for account in ready["accounts"])


def test_media_check_missing_file_is_successful_response_with_aliases() -> None:
    daemon = _SlowReadDaemon()
    app = _test_app(daemon, HubEventBus())
    with TestClient(app) as client:
        response = client.post(
            "/api/stores/perf-store/sync/media-check",
            json={"files": ["not-uploaded.jpg"]},
        )
        assert response.status_code == 200
        assert response.json()["exists"] is False
        assert response.json()["missing"] == ["not-uploaded.jpg"]
        assert daemon.media_filenames == ["not-uploaded.jpg"]

        get_response = client.get(
            "/api/stores/perf-store/sync/media-check",
            params={"filename": "also-missing.png"},
        )
        assert get_response.status_code == 200
        assert get_response.json()["exists"] is False
        assert get_response.json()["missing"] == ["also-missing.png"]


def test_sse_heartbeat_and_static_cache_headers(monkeypatch) -> None:
    import nnos.v3_server.routers.events as events_module

    monkeypatch.setattr(events_module, "SSE_HEARTBEAT_INTERVAL_SEC", 0.01)
    app = _test_app(_SlowReadDaemon(), HubEventBus())
    with TestClient(app) as client:
        with client.stream("GET", "/api/events") as response:
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-cache, no-transform"
            lines = iter(response.iter_lines())
            assert next(lines).startswith("event: connected")
            next(lines)
            next(lines)
            assert next(lines) == ": ping"

        versioned = client.get("/shared/api.js?v=208")
        assert versioned.status_code == 200
        assert versioned.headers["cache-control"] == "public, max-age=0, must-revalidate"
        assert "etag" in versioned.headers
        versioned_css = client.get("/shared/tokens.css?v=208")
        assert versioned_css.status_code == 200
        assert versioned_css.headers["cache-control"] == "public, max-age=0, must-revalidate"
        assert "etag" in versioned_css.headers
        icon = client.get("/icons/admin-192.png")
        assert icon.status_code == 200
        assert icon.headers["cache-control"].startswith("public, max-age=86400")
        html = client.get("/admin")
        assert html.status_code == 200
        assert html.headers["cache-control"] == "no-cache"
