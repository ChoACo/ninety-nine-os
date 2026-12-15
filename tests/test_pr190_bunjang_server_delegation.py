"""PR-190: Delegate Bunjang instant/batch uploads from Main PC OS to 24h Server PC."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.sync_client import RemoteCdpCommandDelegate


def test_remote_delegate_routes_bunjang_instant_and_batch_to_server_pc() -> None:
    calls: list[tuple[str, dict]] = []

    class _FakeClient:
        def start_bunjang_publish(
            self,
            store_id: str,
            sku_ids: list[str],
            *,
            mode: str = "instant",
            batch_size: int = 50,
            submit: bool = True,
        ) -> dict:
            calls.append(
                (
                    "start",
                    {
                        "store_id": store_id,
                        "sku_ids": sku_ids,
                        "mode": mode,
                        "batch_size": batch_size,
                        "submit": submit,
                    },
                )
            )
            return {"ok": True}

        def get_bunjang_publish_status(self, store_id: str) -> dict:
            return {
                "store_id": store_id,
                "status": "COMPLETED",
                "progress_current": 2,
                "progress_total": 2,
                "message": "서버 번장 등록 완료 2건",
                "result_summary": "서버 번장 등록 완료 2건",
            }

    local_called = False

    def _local_instant(*_a, **_kw):
        nonlocal local_called
        local_called = True
        return "LOCAL"

    runtime = SimpleNamespace(
        publish_bunjang_instant=_local_instant,
        publish_bunjang_batch=_local_instant,
        open_channel_login=lambda ch, act: "LOCAL_CHROME",
    )
    RemoteCdpCommandDelegate.attach(runtime, _FakeClient(), "damine", poll_interval_sec=0.01)

    res_i = runtime.publish_bunjang_instant(["SKU-1", "SKU-2"], submit=True)
    res_b = runtime.publish_bunjang_batch(["SKU-3"], batch_size=25, submit=False)
    login_msg = runtime.open_channel_login("bunjang", "default")

    assert not local_called
    assert "서버 번장 등록 완료 2건" in res_i
    assert "서버 번장 등록 완료 2건" in res_b
    assert calls[0][1]["mode"] == "instant"
    assert calls[1][1]["mode"] == "batch"
    assert calls[1][1]["batch_size"] == 25
    assert "서버 PC 전담" in login_msg


def test_daemon_start_bunjang_publish_executes_under_bunjang_session_lock() -> None:
    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.RLock()
    daemon._channel_session_lock_guard = threading.Lock()
    daemon._channel_session_locks = {}
    daemon._bunjang_publish_jobs = {}
    published: list[tuple[str, str]] = []

    class _Bus:
        def publish(self, event_type: str, store_id: str, payload: dict) -> None:
            published.append((event_type, store_id))

    daemon._event_bus = _Bus()

    def _instant(sku_ids, *, submit=True, progress_callback=None):
        if progress_callback:
            progress_callback(1, len(sku_ids), "등록 중")
        return f"즉시 등록 완료 {len(sku_ids)}건"

    daemon._runtimes = {"ninety_nine": SimpleNamespace(publish_bunjang_instant=_instant)}
    job = daemon.start_bunjang_publish("ninety_nine", sku_ids=["SKU-A", "SKU-B"], mode="instant")
    assert job["status"] in {"RUNNING", "COMPLETED"}

    for _ in range(50):
        snap = daemon.get_bunjang_publish_status("ninety_nine")
        if snap["status"] in {"COMPLETED", "FAILED"}:
            break
        time.sleep(0.02)
    assert snap["status"] == "COMPLETED"
    assert snap["result_summary"] == "즉시 등록 완료 2건"
    assert any(ev == "bunjang_publish_finished" for ev, _ in published)
