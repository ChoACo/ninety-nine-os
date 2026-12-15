"""PR-187: 6-session Chrome mutex, Damine permission pin-tab status, and 1h watchdog."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

from nnos.channels.band.shell_band.band_session import BandSession
from nnos.hub.auth_tokens import ROLE_ADMIN, ROLE_PICKUP
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.event_bus import HubEvent
from nnos.hub.web_push import map_hub_event_to_push


def _make_minimal_daemon(tmp_path: Path, runtimes: dict) -> HeadlessHubDaemon:
    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.RLock()
    daemon._runtimes = dict(runtimes)
    daemon._engines = {}
    daemon._channel_session_lock_guard = threading.Lock()
    daemon._channel_session_locks = {}
    daemon._session_watchdog_interval_sec = 3600.0
    daemon._session_watchdog_last_mono = 0.0
    daemon._session_watchdog_last_alert_mono = 0.0
    daemon._session_watchdog_last_alert_key = ""
    daemon._session_watchdog_snapshot = {}
    daemon._started_at = time.monotonic() - 300.0
    daemon._live_ops_feed = []
    daemon._published_events = []

    class _FakeBus:
        def publish(self, event_type: str, store_id: str, payload: dict) -> None:
            daemon._published_events.append((event_type, store_id, payload))

    daemon._event_bus = _FakeBus()
    daemon._resolve_store_band_root = lambda sid: tmp_path / sid / "band"
    return daemon


def test_per_session_mutex_serializes_same_account_and_allows_parallel_other_store(
    tmp_path: Path,
) -> None:
    daemon = _make_minimal_daemon(tmp_path, {})
    events: list[str] = []

    def _hold_damine_band1() -> None:
        with daemon._acquire_channel_session_lock("damine", "band", "default"):
            events.append("d1_enter")
            time.sleep(0.12)
            events.append("d1_exit")

    def _second_damine_band1() -> None:
        time.sleep(0.02)
        with daemon._acquire_channel_session_lock("damine", "band", "default"):
            events.append("d2_enter")

    def _parallel_nn_band1() -> None:
        time.sleep(0.02)
        with daemon._acquire_channel_session_lock("ninety_nine", "band", "default"):
            events.append("nn_enter")

    t1 = threading.Thread(target=_hold_damine_band1)
    t2 = threading.Thread(target=_second_damine_band1)
    t3 = threading.Thread(target=_parallel_nn_band1)
    for t in (t1, t2, t3):
        t.start()
    for t in (t1, t2, t3):
        t.join(timeout=3.0)

    # Same session must serialize (d2 enters strictly after d1 exits).
    assert events.index("d1_exit") < events.index("d2_enter")
    # Different store session runs in parallel before d1 exits.
    assert events.index("nn_enter") < events.index("d1_exit")


def test_band_session_status_reports_permission_tab_ready(tmp_path: Path, monkeypatch) -> None:
    session = BandSession(root=tmp_path)
    session.profile.mkdir(parents=True, exist_ok=True)
    (session.profile / "DevToolsActivePort").write_text(
        "9222\n/devtools/browser/abc\n", encoding="utf-8"
    )

    def _fake_read(port: int, route: str):
        if route == "/json/version":
            return {
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc",
                "User-Agent": "Chrome/120",
                "Browser": "Chrome/120",
            }
        return [
            {"type": "page", "id": "p1", "url": "https://www.band.us/band/72376285/post"},
            {
                "type": "page",
                "id": "p2",
                "url": "https://www.band.us/band/72376285/setting/member-permission",
            },
        ]

    monkeypatch.setattr(session, "_read", _fake_read)
    state = session.status()
    assert state["connected"] is True
    assert state["logged_in_page"] is True
    assert state["permission_tab_ready"] is True
    assert state["open_band_tabs"] == 2


def test_watchdog_detects_dropped_sessions_and_emits_admin_only_push(tmp_path: Path) -> None:
    def _open_nn(channel: str, action: str) -> str:
        return "로그인 필요"

    def _open_damine(channel: str, action: str) -> str:
        if channel == "band" and action == "status:default":
            return "로그인됨 (다미네_배송~금요일만)"
        return "로그인 필요"

    daemon = _make_minimal_daemon(
        tmp_path,
        {
            "ninety_nine": SimpleNamespace(open_channel_login=_open_nn),
            "damine": SimpleNamespace(open_channel_login=_open_damine),
        },
    )

    snap = daemon.check_all_channel_sessions(
        ensure_damine_permission_tab=False,
        notify_on_logout=True,
    )
    assert snap["total_sessions"] == 6
    assert snap["logged_in_count"] == 1
    assert snap["dropped_count"] == 5
    assert "다미네 밴드1" not in snap["dropped_labels"]
    assert "나인티 번장" in snap["dropped_labels"]
    assert len(daemon._published_events) == 1
    ev_type, ev_store, ev_payload = daemon._published_events[0]
    assert ev_type == "channel_session_logout_alert"
    assert ev_store == "hub"

    evt = HubEvent(
        event_type=ev_type,
        store_id=ev_store,
        payload=ev_payload,
    )
    notif = map_hub_event_to_push(evt)
    assert notif is not None
    assert notif["roles"] == (ROLE_ADMIN,)
    assert ROLE_PICKUP not in notif["roles"]
    assert notif["urgent"] is True
