from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox, QPushButton, QWidget

from nnos.bootstrap import NnosRuntime
from nnos.channels.band.shell_band.band_session import BandSession
from nnos.hud.app import MissionControlWindow
from nnos.hud.session_error_prompt import prompt_open_failed_session
from nnos.ledger.connection import LedgerDatabase
from nnos.transports.web_cdp import WebCDPTransport


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-28-1-tests"])


class _Launcher:
    def __init__(self, chrome_path: Path) -> None:
        self.chrome_path = chrome_path
        self.arguments: list[str] = []
        self.spawn_history: list[list[str]] = []

    def resolve_chrome_path(self) -> Path:
        return self.chrome_path

    def spawn(self, arguments: list[str]) -> int:
        self.arguments = arguments
        self.spawn_history.append(arguments)
        return 1001


def test_web_cdp_relaunches_visible_after_background_mode_change(
    tmp_path: Path,
) -> None:
    launcher = _Launcher(tmp_path / "chrome.exe")
    transport = WebCDPTransport(
        channel_name="bunjang",
        target_url="https://seller.bunjang.co.kr/proshop/upload",
        profile_root=tmp_path / "profile",
        background=True,
        launcher=launcher,  # type: ignore[arg-type]
        open_poll_attempts=1,
        open_poll_interval_sec=0,
        sleep_fn=lambda _seconds: None,
    )
    verified = SimpleNamespace(endpoint="http://127.0.0.1:12345")
    probes = iter((None, verified, verified, None, verified))
    transport._probe_verified_endpoint = lambda: next(probes)  # type: ignore[method-assign]
    events: list[str] = []

    def close() -> None:
        events.append("close")
        transport._running_background = None

    transport.close = close  # type: ignore[method-assign]
    transport.ensure_single_tab = lambda: None  # type: ignore[method-assign]
    transport.check_transport = lambda: SimpleNamespace(  # type: ignore[method-assign]
        connected=True
    )
    background_health = transport.open()
    transport.set_background_mode(False)

    health = transport.open()

    assert background_health.connected is True
    assert health.connected is True
    assert events == ["close"]
    assert "--start-minimized" in launcher.spawn_history[0]
    assert "--start-minimized" not in launcher.spawn_history[1]
    assert "--start-minimized" not in launcher.arguments
    assert "--headless=new" not in launcher.arguments


def test_runtime_background_mode_updates_all_registered_web_cdp_transports(
    tmp_path: Path,
) -> None:
    transport = WebCDPTransport(
        channel_name="bunjang",
        target_url="https://seller.bunjang.co.kr/proshop/upload",
        profile_root=tmp_path / "profile",
    )
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.channel_registry = SimpleNamespace(
        transports=lambda: (transport, object())
    )  # type: ignore[assignment]

    runtime.set_chrome_background_mode(True)

    assert runtime.chrome_background_mode is True
    assert transport._background is True


def test_band_session_relaunches_visible_after_background_mode_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = BandSession(tmp_path / "band-profile")
    session._last_background = True
    states = iter(
        (
            {"connected": False, "target_ready": False},
            {"connected": True, "target_ready": True},
            {"connected": True, "target_ready": True},
            {"connected": False, "target_ready": False},
            {"connected": True, "target_ready": True, "endpoint": "http://localhost"},
        )
    )
    session.status = lambda: next(states)  # type: ignore[method-assign]
    events: list[str] = []

    def close() -> None:
        events.append("close")
        session._last_background = None

    session.close = close  # type: ignore[method-assign]
    monkeypatch.setattr(
        BandSession,
        "chrome_path",
        staticmethod(lambda: tmp_path / "chrome.exe"),
    )

    def launch(arguments: list[str], **_kwargs: Any) -> None:
        events.append("launch")
        events.append("headless" if "--headless=new" in arguments else "visible")

    monkeypatch.setattr(
        "nnos.channels.band.shell_band.band_session.subprocess.Popen", launch
    )
    monkeypatch.setattr(
        "nnos.channels.band.shell_band.band_session.time.sleep", lambda _seconds: None
    )

    background_result = session.open(background=True)
    result = session.open(background=False)

    assert background_result["connected"] is True
    assert result["connected"] is True
    assert events == ["launch", "headless", "close", "launch", "visible"]
    assert session._last_background is False


def test_band_blind_checkbox_and_top_session_button_are_removed(
    qapp: QApplication, tmp_path: Path
) -> None:
    db = LedgerDatabase(tmp_path / "session-ui.sqlite3")
    window = MissionControlWindow(db)
    try:
        assert not hasattr(window.inventory_matrix, "band_blind_checkbox")
        assert not hasattr(window, "session_button")
        assert not any(
            button.text() == "🖥 세션 보기 / 숨기기"
            for button in window.findChildren(QPushButton)
        )
    finally:
        window.close()
    _ = qapp


@pytest.mark.parametrize(
    ("answer", "expected_calls"),
    (
        (QMessageBox.StandardButton.Yes, [("band", "slot2")]),
        (QMessageBox.StandardButton.No, []),
    ),
)
def test_failed_session_prompt_opens_exact_session_only_on_yes(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    answer: QMessageBox.StandardButton,
    expected_calls: list[tuple[str, str]],
) -> None:
    parent = QWidget()
    calls: list[tuple[str, str]] = []
    runtime = SimpleNamespace(
        open_channel_login=lambda channel, account: calls.append((channel, account))
    )
    question: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _parent, _title, text, *_args: question.append(text) or answer,
    )

    result = prompt_open_failed_session(
        parent,
        runtime,
        channel="band",
        account="slot2",
        title="세션 실패",
        error_text="테스트 오류",
    )

    assert result is (answer == QMessageBox.StandardButton.Yes)
    assert calls == expected_calls
    assert "[네이버밴드 계정 2]" in question[0]
    parent.close()
    _ = qapp
