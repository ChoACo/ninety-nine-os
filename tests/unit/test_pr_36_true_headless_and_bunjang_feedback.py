"""PR-36 regression tests: true Chrome headless for background mode, post-batch browser cleanup,
and BunjangStudioView completion/failure QMessageBox feedback.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox

from nnos.domain.enums import ChannelCode
from nnos.hud.views.bunjang_studio_view import BunjangStudioView
from nnos.ledger.connection import LedgerDatabase
from nnos.services.bunjang_service import BunjangServiceMixin
from nnos.transports.web_cdp import build_chrome_launch_arguments


def test_background_chrome_uses_true_headless_new_without_offscreen_hack(
    tmp_path: Path,
) -> None:
    args = build_chrome_launch_arguments(
        chrome_executable=Path("/usr/bin/chrome"),
        profile_dir=tmp_path / "profile",
        target_url="https://seller.bunjang.co.kr/",
        background=True,
    )
    assert "--headless=new" in args
    assert "--window-position=-32000,-32000" not in args
    assert "--start-minimized" not in args

    visible_args = build_chrome_launch_arguments(
        chrome_executable=Path("/usr/bin/chrome"),
        profile_dir=tmp_path / "profile",
        target_url="https://seller.bunjang.co.kr/",
        background=False,
    )
    assert "--headless=new" not in visible_args


def test_close_background_bunjang_transport_closes_only_when_background() -> None:
    closed: list[str] = []

    class _FakeTransport:
        def __init__(self, *, bg: bool) -> None:
            self._background = bg
            self._running_background = bg

        def close(self) -> None:
            closed.append("closed")

    class _FakeRegistry:
        def __init__(self, transport: _FakeTransport) -> None:
            self._transport = transport

        def get(self, channel: ChannelCode, account: str = "default") -> object:
            assert channel == ChannelCode.BUNJANG
            return SimpleNamespace(transport=self._transport)

    svc = BunjangServiceMixin.__new__(BunjangServiceMixin)
    svc.channel_registry = _FakeRegistry(_FakeTransport(bg=False))
    svc._close_background_bunjang_transport()
    assert closed == []

    svc.channel_registry = _FakeRegistry(_FakeTransport(bg=True))
    svc._close_background_bunjang_transport()
    assert closed == ["closed"]


def test_bunjang_studio_view_shows_popup_for_success_partial_failure_and_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    popups: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _parent, title, text: popups.append(("info", title, text)),
    )
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _parent, title, text: popups.append(("warn", title, text)),
    )

    with LedgerDatabase(tmp_path / "bunjang-feedback.sqlite3") as db:
        view = BunjangStudioView(db)
        try:
            view.show()
            view._task_sku_ids = ("sku_1", "sku_2")
            view._finish_publish(
                "번개장터 일괄 등록 완료 · 성공 2벌 · 실패/미준비 0벌 · 기존 등록 건너뜀 0벌"
            )
            assert popups[-1][0] == "info"
            assert "성공 2벌" in popups[-1][2]

            view._task_sku_ids = ("sku_3",)
            view._finish_publish(
                "번개장터 일괄 등록 완료 · 성공 0벌 · 실패/미준비 1벌 · 기존 등록 건너뜀 0벌"
            )
            assert popups[-1][0] == "warn"
            assert "실패/미준비 1벌" in popups[-1][2]

            view._on_task_failed("세션 만료로 실패했습니다.")
            assert popups[-1][0] == "warn"
            assert "세션 만료" in popups[-1][2]
        finally:
            view.close()
