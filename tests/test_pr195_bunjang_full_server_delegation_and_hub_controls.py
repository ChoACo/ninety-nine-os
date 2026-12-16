"""PR-195: Full Main PC Bunjang server delegation + 3 Hub Control sync buttons."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.sync_client import RemoteCdpCommandDelegate


def _make_stub_daemon(runtime: object, store_id: str = "ninety_nine") -> HeadlessHubDaemon:
    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.RLock()
    daemon._runtimes = {store_id: runtime}
    daemon._bunjang_sync_jobs = {}
    daemon._channel_session_locks = {}
    daemon._channel_session_lock_guard = threading.Lock()
    daemon._event_bus = MagicMock()
    daemon._append_live_op = MagicMock()
    return daemon


def test_daemon_start_bunjang_sync_sold_30d_runs_import_and_sold_scan() -> None:
    calls: list[tuple[str, object]] = []
    rt = SimpleNamespace(
        import_bunjang_sold_orders=lambda *, days=30: (
            calls.append(("import", days))
            or {
                "total_fetched": 14,
                "imported_new": 3,
                "updated_existing": 5,
                "skipped_already_sold": 6,
            }
        ),
        run_bunjang_sync_sold=lambda: (
            calls.append(("sold_sync", None))
            or {"scanned_pages": 2, "scanned_rows": 40, "newly_sold_count": 2}
        ),
        sync_bunjang_live_listings=lambda: calls.append(("live", None)) or {"total": 99},
    )
    daemon = _make_stub_daemon(rt)
    job = daemon.start_bunjang_full_sync("ninety_nine", mode="sold_30d", days=30)
    assert job["mode"] == "sold_30d"
    assert job["days"] == 30

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        st = daemon.get_bunjang_sync_status("ninety_nine")
        if st["status"] in {"COMPLETED", "FAILED"}:
            break
        time.sleep(0.02)

    st = daemon.get_bunjang_sync_status("ninety_nine")
    assert st["status"] == "COMPLETED"
    assert ("import", 30) in calls
    assert ("sold_sync", None) in calls
    assert ("live", None) not in calls
    assert "30일 판매완료 14건" in st["result_summary"]
    assert st["result"]["sold_orders"]["imported_new"] == 3


def test_daemon_run_bunjang_remote_action_dispatches_under_lock() -> None:
    seen: list[tuple[str, object]] = []
    rt = SimpleNamespace(
        hide_bunjang_skus=lambda ids: seen.append(("hide", ids)) or {"hidden": len(ids)},
        set_bunjang_hidden_batch=lambda ids, *, hidden=True: (
            seen.append(("set_hidden", (ids, hidden))) or {"ok": True}
        ),
        delete_bunjang_remote_and_ledger=lambda ids: (
            seen.append(("delete", ids)) or {"deleted": len(ids)}
        ),
        push_bunjang_updates=lambda ids: (
            seen.append(("push", ids)) or {"pushed": len(ids)}
        ),
        reconcile_bunjang_sold_against_band=lambda: (
            seen.append(("reconcile", None)) or {"matched": 1}
        ),
    )
    daemon = _make_stub_daemon(rt)

    r1 = daemon.run_bunjang_remote_action("ninety_nine", "hide_skus", {"sku_ids": ["S1"]})
    assert r1["result"] == {"hidden": 1}
    r2 = daemon.run_bunjang_remote_action(
        "ninety_nine", "set_hidden_batch", {"sku_ids": ["S1"], "hidden": False}
    )
    assert r2["ok"] is True
    r3 = daemon.run_bunjang_remote_action("ninety_nine", "delete_remote", {"sku_ids": ["S2"]})
    assert r3["result"] == {"deleted": 1}
    r4 = daemon.run_bunjang_remote_action("ninety_nine", "push_updates", {"sku_ids": ["S3"]})
    assert r4["result"] == {"pushed": 1}
    r5 = daemon.run_bunjang_remote_action("ninety_nine", "reconcile_sold_band", {})
    assert r5["result"] == {"matched": 1}
    assert [x[0] for x in seen] == ["hide", "set_hidden", "delete", "push", "reconcile"]


def test_remote_cdp_delegate_blocks_all_local_bunjang_sessions() -> None:
    local_called: list[str] = []

    def _bomb(name: str):
        def _fn(*_a, **_kw):
            local_called.append(name)
            raise AssertionError(f"Local Bunjang method {name} must NOT run when delegated!")
        return _fn

    rt = SimpleNamespace(
        run_bunjang_sync_sold=_bomb("run_bunjang_sync_sold"),
        sync_bunjang_live_listings=_bomb("sync_bunjang_live_listings"),
        import_bunjang_sold_orders=_bomb("import_bunjang_sold_orders"),
        push_all_dirty_bunjang_updates=_bomb("push_all_dirty_bunjang_updates"),
        sync_bunjang_registration_queue=_bomb("sync_bunjang_registration_queue"),
        cleanup_band_sold_bunjang_after_grace=_bomb("cleanup_band_sold_bunjang_after_grace"),
        hide_bunjang_skus=_bomb("hide_bunjang_skus"),
        set_bunjang_hidden_batch=_bomb("set_bunjang_hidden_batch"),
        delete_bunjang_remote_and_ledger=_bomb("delete_bunjang_remote_and_ledger"),
        push_bunjang_updates=_bomb("push_bunjang_updates"),
        reconcile_bunjang_sold_against_band=_bomb("reconcile_bunjang_sold_against_band"),
        crawl_and_rebuild_bunjang_ledger=_bomb("crawl_and_rebuild_bunjang_ledger"),
        warm_bunjang_role_tabs=_bomb("warm_bunjang_role_tabs"),
    )

    client = MagicMock()
    client.start_bunjang_sync.return_value = {"ok": True}
    client.get_bunjang_sync_status.return_value = {
        "status": "COMPLETED",
        "result_summary": "서버 PC 동기화 완료",
        "result": {
            "sold_sync": {"scanned_pages": 3, "newly_sold_count": 1},
            "live": {"total": 25},
            "sold_orders": {"imported_new": 4},
        },
    }
    client.run_bunjang_action.return_value = {"ok": True, "result": {"updated": 1}}

    RemoteCdpCommandDelegate.attach(rt, client, "ninety_nine", poll_interval_sec=0.01)
    assert rt._remote_cdp_delegated is True

    assert rt.run_bunjang_sync_sold()["scanned_pages"] == 3
    assert rt.sync_bunjang_live_listings()["total"] == 25
    assert rt.import_bunjang_sold_orders(days=30)["imported_new"] == 4
    assert rt.push_all_dirty_bunjang_updates()["delegated"] is True
    assert rt.sync_bunjang_registration_queue()["delegated"] is True
    assert rt.cleanup_band_sold_bunjang_after_grace()["delegated"] is True
    assert rt.crawl_and_rebuild_bunjang_ledger()["delegated"] is True
    assert rt.hide_bunjang_skus(["S1"])["updated"] == 1
    assert rt.set_bunjang_hidden_batch(["S1"], hidden=True)["updated"] == 1
    assert rt.delete_bunjang_remote_and_ledger(["S1"])["updated"] == 1
    assert rt.push_bunjang_updates(["S1"])["updated"] == 1
    assert rt.reconcile_bunjang_sold_against_band()["updated"] == 1
    assert rt.warm_bunjang_role_tabs()["skipped_on_main_pc"] is True

    assert local_called == []
    assert client.start_bunjang_sync.call_count == 7
    assert client.run_bunjang_action.call_count == 5


def test_admin_hub_control_card_contains_three_sync_buttons() -> None:
    app_js = Path("src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert 'id="hubBandScanQuickBtn"' in app_js
    assert 'id="hubBandScanFullBtn"' in app_js
    assert 'id="hubBunjangSold30dBtn"' in app_js
    assert 'mode: "sold_30d", days: 30' in app_js
    assert 'evt === "bunjang_sync_finished"' in app_js

    idx_html = Path("src/nnos/hub/web/admin/index.html").read_text(encoding="utf-8")
    assert "/admin/app.js?v=195" in idx_html

    sw_js = Path("src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert 'const SHELL_CACHE = "nnos-shell-v4-zk"' in sw_js
