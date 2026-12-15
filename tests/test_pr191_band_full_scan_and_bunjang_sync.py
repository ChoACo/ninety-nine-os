"""PR-191: Accept mode='full' for 30-day Band scan and add Server PC Bunjang full sync."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from nnos.hub.daemon import HeadlessHubDaemon


def _make_daemon(runtime) -> HeadlessHubDaemon:
    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.RLock()
    daemon._channel_session_lock_guard = threading.Lock()
    daemon._channel_session_locks = {}
    daemon._band_scan_jobs = {}
    daemon._bunjang_sync_jobs = {}
    daemon._live_ops_feed = []
    daemon._runtimes = {"damine": runtime}

    class _Bus:
        def publish(self, *_args, **_kwargs) -> None:
            return None

    daemon._event_bus = _Bus()
    return daemon


def test_start_band_scan_accepts_full_30d_mode() -> None:
    called: dict = {}

    def _import_30d(*, days=30, background=True, progress_callback=None):
        called["days"] = days
        return {"total_posts": 120, "matched_skus": 95, "band_sold_synced": 14}

    daemon = _make_daemon(SimpleNamespace(import_band_30d_ledger=_import_30d))
    job = daemon.start_band_scan("damine", mode="full", days=30)
    assert job["mode"] == "full"
    for _ in range(50):
        snap = daemon.get_band_scan_status("damine")
        if snap["status"] in {"COMPLETED", "FAILED"}:
            break
        time.sleep(0.02)
    assert snap["status"] == "COMPLETED"
    assert called["days"] == 30


def test_start_bunjang_full_sync_runs_live_and_sold_sync() -> None:
    order: list[str] = []

    def _live():
        order.append("live")
        return {"total": 48}

    def _sold():
        order.append("sold")
        return "판매완료 3건"

    daemon = _make_daemon(
        SimpleNamespace(
            sync_bunjang_live_listings=_live,
            run_bunjang_sync_sold=_sold,
        )
    )
    daemon.start_bunjang_full_sync("damine")
    for _ in range(50):
        snap = daemon.get_bunjang_sync_status("damine")
        if snap["status"] in {"COMPLETED", "FAILED"}:
            break
        time.sleep(0.02)
    assert snap["status"] == "COMPLETED"
    assert order == ["live", "sold"]
