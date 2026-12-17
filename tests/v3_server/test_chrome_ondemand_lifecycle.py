"""Tests for 8GB Server PC on-demand Chrome lifecycle, lock, flags, and IDLE status."""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import pytest

from nnos.channels.band.shell_band.band_session import DEFAULT_BAND_URL, BandSession
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.transports.chrome_guard import (
    DEFAULT_BAND_CHROME_IDLE_SEC,
    LIGHTWEIGHT_AUTOMATION_FLAGS,
    acquire_global_chrome_lock,
    block_heavy_resources,
    get_band_chrome_idle_sec,
)
from nnos.transports.web_cdp import build_chrome_launch_arguments


def _wait_for(predicate, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def test_lightweight_flags_applied_only_in_background_mode(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("BAND_CHROME_HEADLESS", raising=False)
    bg_args = build_chrome_launch_arguments(
        chrome_executable=Path("chrome.exe"),
        profile_dir=tmp_path / "prof",
        target_url="https://www.band.us",
        background=True,
    )
    assert "--headless=new" not in bg_args
    for flag in LIGHTWEIGHT_AUTOMATION_FLAGS:
        assert flag in bg_args
    assert "--renderer-process-limit=2" in bg_args

    monkeypatch.setenv("BAND_CHROME_HEADLESS", "1")
    headless_bg_args = build_chrome_launch_arguments(
        chrome_executable=Path("chrome.exe"),
        profile_dir=tmp_path / "prof",
        target_url="https://www.band.us",
        background=True,
    )
    assert "--headless=new" in headless_bg_args
    for flag in LIGHTWEIGHT_AUTOMATION_FLAGS:
        assert flag in headless_bg_args

    gui_args = build_chrome_launch_arguments(
        chrome_executable=Path("chrome.exe"),
        profile_dir=tmp_path / "prof",
        target_url="https://www.band.us",
        background=False,
    )
    assert "--headless=new" not in gui_args
    for flag in LIGHTWEIGHT_AUTOMATION_FLAGS:
        assert flag not in gui_args


def test_band_session_open_applies_flags_and_headless_switch(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        BandSession,
        "chrome_path",
        staticmethod(lambda: Path("chrome.exe")),
    )

    def _run_open(
        profile: Path,
        *,
        env_headless: str | None,
        background: bool = True,
    ) -> list[str]:
        if env_headless is None:
            monkeypatch.delenv("BAND_CHROME_HEADLESS", raising=False)
        else:
            monkeypatch.setenv("BAND_CHROME_HEADLESS", env_headless)
        session = BandSession(root=profile)
        responses = iter(
            [
                {"connected": False, "target_ready": False},
                {"connected": True, "target_ready": True},
            ]
        )
        monkeypatch.setattr(session, "status", lambda: next(responses))
        launched: list[str] = []

        def _capture(args, **kwargs):
            launched.extend(list(args))
            return subprocess.DEVNULL

        monkeypatch.setattr(
            "nnos.channels.band.shell_band.band_session.subprocess.Popen",
            _capture,
        )
        session.open(background=background)
        return launched

    args = _run_open(tmp_path / "prof1", env_headless=None)
    assert "--headless=new" not in args
    assert "--renderer-process-limit=2" in args
    assert "--disable-gpu" in args

    headless_args = _run_open(tmp_path / "prof2", env_headless="1")
    assert "--headless=new" in headless_args
    assert "--renderer-process-limit=2" in headless_args

    manual_args = _run_open(
        tmp_path / "prof3",
        env_headless=None,
        background=False,
    )
    assert "--headless=new" not in manual_args
    for flag in LIGHTWEIGHT_AUTOMATION_FLAGS:
        assert flag not in manual_args


def test_global_chrome_lock_serializes_concurrent_workers() -> None:
    active = 0
    max_active = 0
    guard = threading.Lock()

    def _worker() -> None:
        nonlocal active, max_active
        with acquire_global_chrome_lock():
            with guard:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.03)
            with guard:
                active -= 1

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert max_active == 1


def test_band_session_on_demand_closes_on_error_but_preserves_manual_login(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BAND_CHROME_IDLE_SEC", "30")
    session = BandSession(root=tmp_path / "band_prof")
    events: list[str] = []

    monkeypatch.setattr(
        session,
        "open",
        lambda *, background=False: events.append(f"open:{background}")
        or {"connected": True, "endpoint": "http://127.0.0.1:9222"},
    )
    monkeypatch.setattr(session, "close", lambda: events.append("close"))

    with pytest.raises(RuntimeError):
        with session.on_demand(background=True):
            raise RuntimeError("boom")
    assert events == ["open:True", "close"]

    events.clear()
    with session.on_demand(background=False):
        pass
    assert events == ["open:False"]


def test_on_demand_idle_auto_closes_after_timeout(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BAND_CHROME_IDLE_SEC", "0.05")
    session = BandSession(root=tmp_path / "band_prof")
    events: list[str] = []
    monkeypatch.setattr(
        session,
        "open",
        lambda *, background=True: events.append(f"open:{background}")
        or {"connected": True, "endpoint": "http://127.0.0.1:9222"},
    )
    monkeypatch.setattr(session, "close", lambda: events.append("close"))

    with session.on_demand(background=True):
        pass
    assert events == ["open:True"]
    assert _wait_for(lambda: events == ["open:True", "close"])


def test_on_demand_zero_idle_closes_immediately(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BAND_CHROME_IDLE_SEC", "0")
    session = BandSession(root=tmp_path / "band_prof")
    events: list[str] = []
    monkeypatch.setattr(
        session,
        "open",
        lambda *, background=True: events.append("open") or {"connected": True},
    )
    monkeypatch.setattr(session, "close", lambda: events.append("close"))

    with session.on_demand(background=True):
        pass
    assert events == ["open", "close"]


def test_manual_login_session_is_never_auto_closed(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BAND_CHROME_IDLE_SEC", "0.02")
    session = BandSession(root=tmp_path / "band_prof")
    events: list[str] = []
    monkeypatch.setattr(
        session,
        "open",
        lambda *, background=False: events.append(f"open:{background}")
        or {"connected": True},
    )
    monkeypatch.setattr(session, "close", lambda: events.append("close"))

    with session.on_demand(background=False):
        pass
    time.sleep(0.08)
    assert events == ["open:False"]


def test_new_profile_closes_previous_idle_chrome_session(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BAND_CHROME_IDLE_SEC", "30")
    first = BandSession(root=tmp_path / "band1")
    second = BandSession(root=tmp_path / "band2")
    events: list[str] = []
    monkeypatch.setattr(first, "open", lambda *, background=True: {"connected": True})
    monkeypatch.setattr(first, "close", lambda: events.append("close:first"))
    monkeypatch.setattr(second, "open", lambda *, background=True: {"connected": True})
    monkeypatch.setattr(second, "close", lambda: events.append("close:second"))

    with first.on_demand(background=True):
        pass
    with second.on_demand(background=True):
        pass
    assert events == ["close:first"]
    second._cancel_idle_close()


def test_idle_env_defaults_and_validation(monkeypatch) -> None:
    monkeypatch.delenv("BAND_CHROME_IDLE_SEC", raising=False)
    assert get_band_chrome_idle_sec() == DEFAULT_BAND_CHROME_IDLE_SEC == 30.0
    monkeypatch.setenv("BAND_CHROME_IDLE_SEC", "invalid")
    assert get_band_chrome_idle_sec() == 30.0
    monkeypatch.setenv("BAND_CHROME_IDLE_SEC", "-5")
    assert get_band_chrome_idle_sec() == 30.0
    monkeypatch.setenv("BAND_CHROME_IDLE_SEC", "12.5")
    assert get_band_chrome_idle_sec() == 12.5


def test_pending_idle_timer_is_cancelled_when_profile_is_reused(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BAND_CHROME_IDLE_SEC", "0.03")
    session = BandSession(root=tmp_path / "band_prof")
    events: list[str] = []
    monkeypatch.setattr(
        session,
        "status",
        lambda: {"connected": True, "target_ready": True, "headless": True},
    )
    monkeypatch.setattr(session, "close", lambda: events.append("close"))

    with acquire_global_chrome_lock():
        with session.on_demand(background=True):
            pass
        # Let the idle timer fire while the global lock is still held so it
        # awaits the lock instead of closing immediately.
        time.sleep(0.08)
        session.open(background=True)

    time.sleep(0.08)
    assert events == []


def test_idle_close_failure_falls_back_to_force_terminate(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BAND_CHROME_IDLE_SEC", "0.03")
    session = BandSession(root=tmp_path / "band_prof")
    forced: list[bool] = []
    monkeypatch.setattr(session, "open", lambda *, background=True: {"connected": True})
    monkeypatch.setattr(
        session,
        "close",
        lambda: (_ for _ in ()).throw(RuntimeError("close failed")),
    )
    monkeypatch.setattr(
        session,
        "_force_terminate_profile_chrome",
        lambda: forced.append(True),
    )

    with session.on_demand(background=True):
        pass
    assert _wait_for(lambda: forced == [True])


def test_block_heavy_resources_aborts_image_media_font() -> None:
    handlers: list = []

    class _FakeTarget:
        def route(self, pattern: str, fn) -> None:
            assert pattern == "**/*"
            handlers.append(fn)

    class _FakeRoute:
        def __init__(self, rtype: str) -> None:
            self.request = type("Req", (), {"resource_type": rtype})()
            self.aborted = False
            self.continued = False

        def abort(self) -> None:
            self.aborted = True

        def continue_(self) -> None:
            self.continued = True

    block_heavy_resources(_FakeTarget())
    assert len(handlers) == 1
    for blocked_type in ("image", "media", "font"):
        r = _FakeRoute(blocked_type)
        handlers[0](r)
        assert r.aborted is True
        assert r.continued is False

    doc_route = _FakeRoute("document")
    handlers[0](doc_route)
    assert doc_route.aborted is False
    assert doc_route.continued is True


def test_band_session_status_idle_on_demand_with_last_login_marker(
    monkeypatch, tmp_path: Path
) -> None:
    session = BandSession(root=tmp_path / "band_prof")
    session.profile.mkdir(parents=True)
    active_port = session.profile / "DevToolsActivePort"
    active_port.write_text(
        "9222\n/devtools/browser/test-browser",
        encoding="utf-8",
    )

    def _fake_read(port: int, route: str):
        assert port == 9222
        if route == "/json/version":
            return {
                "webSocketDebuggerUrl": (
                    "ws://127.0.0.1:9222/devtools/browser/test-browser"
                ),
                "User-Agent": "HeadlessChrome/131",
                "Browser": "Chrome/131",
            }
        if route == "/json/list":
            return [
                {"type": "page", "id": "target-1", "url": DEFAULT_BAND_URL},
            ]
        raise AssertionError(route)

    monkeypatch.setattr(session, "_read", _fake_read)
    running = session.status()
    assert running["connected"] is True
    assert running["logged_in_page"] is True
    assert running["session_valid"] is True
    assert session._login_marker.is_file()

    active_port.unlink()
    idle = session.status()
    assert idle["connected"] is False
    assert idle["idle"] is True
    assert idle["on_demand"] is True
    assert idle["session_valid"] is True
    assert idle["status_label"] == "대기 중 (온디맨드)"


def test_band_session_status_auth_wall_clears_idle_validity(
    monkeypatch, tmp_path: Path
) -> None:
    session = BandSession(root=tmp_path / "band_prof")
    session.profile.mkdir(parents=True)
    active_port = session.profile / "DevToolsActivePort"
    active_port.write_text(
        "9222\n/devtools/browser/test-browser",
        encoding="utf-8",
    )
    state = {"pages": []}

    def _fake_read(port: int, route: str):
        if route == "/json/version":
            return {
                "webSocketDebuggerUrl": (
                    "ws://127.0.0.1:9222/devtools/browser/test-browser"
                ),
                "User-Agent": "HeadlessChrome/131",
                "Browser": "Chrome/131",
            }
        if route == "/json/list":
            return state["pages"]
        raise AssertionError(route)

    monkeypatch.setattr(session, "_read", _fake_read)
    state["pages"] = [{"type": "page", "id": "t1", "url": DEFAULT_BAND_URL}]
    assert session.status()["session_valid"] is True
    assert session._login_marker.is_file()

    state["pages"] = [
        {
            "type": "page",
            "id": "t2",
            "url": "https://auth.band.us/login?redirect=band",
        }
    ]
    auth_status = session.status()
    assert auth_status["auth_wall"] is True
    assert auth_status["session_valid"] is False
    assert not session._login_marker.exists()

    active_port.unlink()
    idle_after_logout = session.status()
    assert idle_after_logout["connected"] is False
    assert idle_after_logout["session_valid"] is False
    assert idle_after_logout["status_label"] == "로그인 필요"


def test_idle_session_status_recognized_as_valid_without_chrome_running() -> None:
    class _FakeRuntime:
        def open_channel_login(self, channel: str, account: str) -> str:
            if channel == "band" and account == "status:default":
                return "대기 중 (온디맨드)"
            if channel == "band" and account == "status:slot2":
                return "대기 중 (세션 유효)"
            if channel == "bunjang":
                return "대기 중 (세션 유효)"
            return "로그인 필요"

    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    rt = _FakeRuntime()
    band_accounts = daemon._probe_band_accounts_uncached(rt)
    assert all(acc["connected"] is True for acc in band_accounts)
    bj_ok, bj_label = daemon._probe_bunjang_status_uncached(rt)
    assert bj_ok is True
    assert "세션 유효" in bj_label
