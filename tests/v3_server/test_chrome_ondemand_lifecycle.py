"""Tests for 8GB Server PC on-demand Chrome lifecycle, lock, flags, and IDLE status."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from nnos.channels.band.shell_band.band_session import BandSession
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.transports.chrome_guard import (
    LIGHTWEIGHT_AUTOMATION_FLAGS,
    acquire_global_chrome_lock,
    block_heavy_resources,
)
from nnos.transports.web_cdp import build_chrome_launch_arguments


def test_lightweight_flags_applied_only_in_background_mode(tmp_path: Path) -> None:
    bg_args = build_chrome_launch_arguments(
        chrome_executable=Path("chrome.exe"),
        profile_dir=tmp_path / "prof",
        target_url="https://www.band.us",
        background=True,
    )
    for flag in LIGHTWEIGHT_AUTOMATION_FLAGS:
        assert flag in bg_args

    gui_args = build_chrome_launch_arguments(
        chrome_executable=Path("chrome.exe"),
        profile_dir=tmp_path / "prof",
        target_url="https://www.band.us",
        background=False,
    )
    assert "--headless=new" not in gui_args
    assert "--blink-settings=imagesEnabled=false" not in gui_args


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


def test_idle_session_status_recognized_as_valid_without_chrome_running() -> None:
    class _FakeRuntime:
        def open_channel_login(self, channel: str, account: str) -> str:
            if channel == "band" and account == "status:default":
                return "대기 중 (세션 유효 · 12-17 07:30)"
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
