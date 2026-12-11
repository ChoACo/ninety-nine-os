"""PR-27.0 manual-only sync and Damine Band comment schedule regressions."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from nnos.domain.entities import KST
from nnos.hud.app import (
    BAND_PERMISSION_ALL_MEMBERS,
    BAND_PERMISSION_LEADERS,
    DAMINE_BAND_COMMENT_CLOSE_KEY,
    DAMINE_BAND_COMMENT_OPEN_KEY,
    MissionControlWindow,
    damine_band_comment_slot,
)
from nnos.ledger.connection import LedgerDatabase


@pytest.fixture(scope="session", autouse=True)
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-27-0"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "pr-27-0.sqlite3")
    yield db
    db.close()


def _at(hour: int, minute: int, day: int = 11) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=KST)


def _wait_for_matrix(window: MissionControlWindow) -> None:
    for _ in range(500):
        QApplication.processEvents()
        if not window.inventory_matrix.has_running_task():
            return
        QTest.qWait(10)
    raise AssertionError("inventory matrix load did not finish")


def test_sync_timers_are_manual_only(ledger_db: LedgerDatabase) -> None:
    window = MissionControlWindow(ledger_db)
    try:
        _wait_for_matrix(window)
        assert window.store_profile_id == "ninety_nine"
        assert window._auto_sync_timer.isActive() is False
        assert window.dashboard.auto_sync_settings == (False, 30)
        assert window.dashboard.auto_sync_toggle.isChecked() is False
        # The 21:30 Band auto-sync timer and its 10-second singleShot are gone.
        assert not hasattr(window, "_band_daily_check_timer")
        assert not hasattr(window, "_check_band_daily_sync")
        assert window._damine_comment_timer is None
    finally:
        window.close()


@pytest.mark.parametrize(
    ("now", "completed", "expected"),
    [
        (_at(20, 59), {}, None),
        (_at(21, 0), {}, (DAMINE_BAND_COMMENT_CLOSE_KEY, BAND_PERMISSION_LEADERS)),
        (_at(21, 29), {}, (DAMINE_BAND_COMMENT_CLOSE_KEY, BAND_PERMISSION_LEADERS)),
        (
            _at(21, 20),
            {DAMINE_BAND_COMMENT_CLOSE_KEY: "2026-12-10"},
            (DAMINE_BAND_COMMENT_CLOSE_KEY, BAND_PERMISSION_LEADERS),
        ),
        (
            _at(21, 20),
            {DAMINE_BAND_COMMENT_CLOSE_KEY: "2026-12-11"},
            None,
        ),
        (
            _at(21, 30),
            {},
            (DAMINE_BAND_COMMENT_OPEN_KEY, BAND_PERMISSION_ALL_MEMBERS),
        ),
        (
            _at(23, 59),
            {DAMINE_BAND_COMMENT_CLOSE_KEY: "2026-12-11"},
            (DAMINE_BAND_COMMENT_OPEN_KEY, BAND_PERMISSION_ALL_MEMBERS),
        ),
        (
            _at(21, 30),
            {DAMINE_BAND_COMMENT_OPEN_KEY: "2026-12-11"},
            None,
        ),
        (
            _at(21, 45),
            {
                DAMINE_BAND_COMMENT_CLOSE_KEY: "2026-12-11",
                DAMINE_BAND_COMMENT_OPEN_KEY: "2026-12-11",
            },
            None,
        ),
    ],
)
def test_damine_comment_slot_windows_and_once_per_day(
    now: datetime,
    completed: dict[str, str],
    expected: tuple[str, str] | None,
) -> None:
    assert damine_band_comment_slot(now, completed) == expected


def test_damine_only_buttons_and_timer(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    ninety_nine = MissionControlWindow(ledger_db, store_profile_id="ninety_nine")
    try:
        _wait_for_matrix(ninety_nine)
        assert ninety_nine._damine_comment_timer is None
        matrix = ninety_nine.inventory_matrix
        assert matrix.band_comment_close_button.isHidden()
        assert matrix.band_comment_open_button.isHidden()
        assert matrix.band_comment_close_button.isEnabled() is False
        assert matrix.band_comment_open_button.isEnabled() is False
    finally:
        ninety_nine.close()

    damine_db = LedgerDatabase(tmp_path / "pr-27-0-damine.sqlite3")
    damine = MissionControlWindow(damine_db, store_profile_id="damine")
    try:
        _wait_for_matrix(damine)
        assert damine.store_profile_id == "damine"
        timer = damine._damine_comment_timer
        assert timer is not None
        assert timer.isActive()
        assert timer.interval() == 30_000
        matrix = damine.inventory_matrix
        assert not matrix.band_comment_close_button.isHidden()
        assert not matrix.band_comment_open_button.isHidden()
        assert matrix.band_comment_close_button.isEnabled()
        assert matrix.band_comment_open_button.isEnabled()
        assert matrix.band_comment_close_button.text() == "🔒 댓글 마감 (리더·공동리더)"
        assert matrix.band_comment_open_button.text() == "🔓 댓글 열기 (모든 멤버)"
    finally:
        damine.close()
        damine_db.close()
