"""End-to-end regression tests for Damine 21:00 close, 21:05 mentions, & reopen gate."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from nnos.domain.damine_lockout import (
    BAND_PERMISSION_ALL_MEMBERS,
    BAND_PERMISSION_LEADERS,
    is_damine_lockout_window_kst,
)
from nnos.domain.enums import SchedulerTaskStatus
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.event_bus import HubEventBus
from nnos.hub.services import closing_service
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.v3_server.system.reboot import is_damine_reboot_lockout

KST = timezone(timedelta(hours=9))


def _make_stub_daemon(db: LedgerDatabase) -> tuple[HeadlessHubDaemon, MagicMock]:
    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.RLock()
    daemon._event_bus = HubEventBus()
    daemon._damine_mention_thread = None
    daemon._damine_mention_retry_after = 0.0
    daemon._damine_permission_thread = None
    daemon._damine_permission_retry_after = 0.0
    daemon._channel_session_locks = {}
    daemon._live_ops = []

    runtime = SimpleNamespace(db=db, band_calls=[])

    def import_band_incremental_ledger(days: int = 2, background: bool = True) -> dict[str, object]:
        runtime.band_calls.append({"days": days, "background": background})
        return {"ok": True, "imported": 1}

    runtime.import_band_incremental_ledger = import_band_incremental_ledger
    runtime.set_band_comment_permission = MagicMock(
        return_value={"ok": True, "changed": True, "fired_at_kst": "2026-12-17T21:00:00+09:00"}
    )
    daemon._runtimes = {"damine": runtime}
    return daemon, runtime


def test_2105_reopen_uses_incremental_ledger_and_ignores_historical_backlog(
    tmp_path,
    monkeypatch,
) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    try:
        daemon, runtime = _make_stub_daemon(db)
        monkeypatch.setattr(
            closing_service,
            "kst_now",
            lambda: datetime(2026, 12, 17, 21, 6, 0, tzinfo=KST),
        )

        # Historical backlog from a prior month must NOT block tonight's reopen.
        daemon.list_damine_winner_review_queue = MagicMock(
            return_value={
                "items": [
                    {
                        "review_id": "2026-11-01-old-1",
                        "created_at": "2026-11-01T21:10:00+09:00",
                        "status": "PENDING",
                    }
                ],
                "pending_count": 33,
                "unconfirmed_sold_count": 0,
                "unconfirmed_count_available": True,
            }
        )
        daemon.set_damine_band_comment_permission = MagicMock(
            return_value={"ok": True, "target_label": BAND_PERMISSION_ALL_MEMBERS}
        )
        daemon._record_damine_comment_open_done = MagicMock()

        res = daemon._check_damine_unconfirmed_and_maybe_reopen(
            "damine",
            trigger_sync=True,
            source="2105_auto",
        )
        assert runtime.band_calls == [{"days": 2, "background": True}]
        assert res["ok"] is True
        assert res["reopened"] is True
        assert res["total_unconfirmed_count"] == 0
        daemon.set_damine_band_comment_permission.assert_called_once_with(
            "damine",
            target_label=BAND_PERMISSION_ALL_MEMBERS,
        )
        daemon._record_damine_comment_open_done.assert_called_once()
    finally:
        close_fn = getattr(db, "close", None)
        if callable(close_fn):
            close_fn()


def test_2105_reopen_holds_when_today_review_or_sold_remains(tmp_path, monkeypatch) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    try:
        daemon, _runtime = _make_stub_daemon(db)
        monkeypatch.setattr(
            closing_service,
            "kst_now",
            lambda: datetime(2026, 12, 17, 21, 7, 0, tzinfo=KST),
        )

        daemon.list_damine_winner_review_queue = MagicMock(
            return_value={
                "items": [
                    {
                        "review_id": "2026-12-17-fail-999",
                        "created_at": "2026-12-17T21:05:30+09:00",
                        "status": "PENDING",
                    }
                ],
                "pending_count": 1,
                "unconfirmed_sold_count": 2,
                "unconfirmed_count_available": True,
            }
        )
        daemon.set_damine_band_comment_permission = MagicMock()

        res = daemon._check_damine_unconfirmed_and_maybe_reopen(
            "damine",
            trigger_sync=False,
            source="2105_auto",
        )
        assert res["ok"] is True
        assert res["reopened"] is False
        assert res["reason"] == "UNCONFIRMED_WINNERS_PENDING"
        assert res["total_unconfirmed_count"] == 3
        daemon.set_damine_band_comment_permission.assert_not_called()
    finally:
        close_fn = getattr(db, "close", None)
        if callable(close_fn):
            close_fn()


def test_2105_partial_failure_enqueues_review_without_infinite_rescan(
    tmp_path,
    monkeypatch,
) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    try:
        daemon, _runtime = _make_stub_daemon(db)
        monkeypatch.setattr(
            closing_service,
            "kst_now",
            lambda: datetime(2026, 12, 17, 21, 5, 5, tzinfo=KST),
        )

        upserted: list[dict[str, object]] = []
        daemon.run_damine_auto_close_winner_mentions = MagicMock(
            return_value={
                "ok": True,
                "mentioned": 4,
                "failed": 1,
                "details": [
                    {
                        "status": "FAILED",
                        "post_url": "https://band.us/band/123/post/999",
                        "buyer_nickname": "홍길동",
                        "winning_price_krw": 25000,
                        "error": "timeout",
                    }
                ],
            }
        )
        daemon._upsert_damine_review_item = lambda sid, item: upserted.append({"sid": sid, **item})
        daemon._check_damine_unconfirmed_and_maybe_reopen = MagicMock(
            return_value={"ok": True, "reopened": False}
        )

        started = daemon._maybe_run_damine_2105_winner_mentions()
        assert started is True
        worker = daemon._damine_mention_thread
        if worker is not None:
            worker.join(timeout=5.0)
        deadline = time.monotonic() + 2.0
        cp = CheckpointRepository(db).get_checkpoint("damine_winner_mention_2105")
        while cp is None and time.monotonic() < deadline:
            time.sleep(0.02)
            cp = CheckpointRepository(db).get_checkpoint("damine_winner_mention_2105")

        assert len(upserted) == 1
        assert upserted[0]["review_id"] == "2026-12-17-fail-999"
        assert upserted[0]["status"] == "PENDING"
        assert daemon._damine_mention_retry_after == 0.0

        assert cp is not None
        assert cp.status == SchedulerTaskStatus.SUCCEEDED
        assert cp.last_planned_for_date == "2026-12-17"

        # Calling again at 21:06 must NOT rescan all 5 uploaders.
        assert daemon._maybe_run_damine_2105_winner_mentions() is False
    finally:
        close_fn = getattr(db, "close", None)
        if callable(close_fn):
            close_fn()


def test_2100_prearm_permission_and_reboot_lockout(tmp_path, monkeypatch) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    try:
        daemon, runtime = _make_stub_daemon(db)
        monkeypatch.setattr(
            closing_service,
            "kst_now",
            lambda: datetime(2026, 12, 17, 20, 58, 10, tzinfo=KST),
        )
        daemon._damine_comment_completed_dates = MagicMock(return_value={})
        daemon._append_live_op = MagicMock()

        started = daemon._maybe_run_damine_comment_permission()
        assert started is True
        worker = daemon._damine_permission_thread
        if worker is not None:
            worker.join(timeout=5.0)
        deadline = time.monotonic() + 2.0
        while not runtime.set_band_comment_permission.called and time.monotonic() < deadline:
            time.sleep(0.02)

        runtime.set_band_comment_permission.assert_called_once()
        args, kwargs = runtime.set_band_comment_permission.call_args
        assert args[0] == BAND_PERMISSION_LEADERS
        assert kwargs["background"] is True
        assert kwargs["execute_at_kst"].hour == 21
        assert kwargs["execute_at_kst"].minute == 0

        # Lockout consistency check
        t_2058 = datetime(2026, 12, 17, 20, 58, 0, tzinfo=KST)
        t_2100 = datetime(2026, 12, 17, 21, 0, 30, tzinfo=KST)
        t_1500 = datetime(2026, 12, 17, 15, 0, 0, tzinfo=KST)
        assert is_damine_lockout_window_kst(t_2058) is True
        assert is_damine_reboot_lockout(t_2058) is True
        assert is_damine_reboot_lockout(t_2100) is True
        assert is_damine_reboot_lockout(t_1500) is False
    finally:
        close_fn = getattr(db, "close", None)
        if callable(close_fn):
            close_fn()
