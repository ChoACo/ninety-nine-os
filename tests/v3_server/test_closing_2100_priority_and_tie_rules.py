"""Regression tests for 21:00 priority closing, tie-break rules, and clockwork."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from nnos.channels.band.shell_band.band_winner_mention import (
    RawBandComment,
    resolve_live_damine_winner,
)
from nnos.domain.damine_lockout import (
    BAND_PERMISSION_LEADERS,
    DAMINE_BAND_COMMENT_CLOSE_KEY,
    damine_band_comment_plan,
    is_damine_lockout_window_kst,
)
from nnos.domain.entities import KST
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.ledger.connection import LedgerDatabase
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine, ClockworkGear
from nnos.transports.chrome_guard import acquire_global_chrome_lock, acquire_priority_chrome_lock


def test_damine_lockout_starts_at_2055_and_prearms_at_2057() -> None:
    assert is_damine_lockout_window_kst(datetime(2026, 12, 20, 20, 54, 59, tzinfo=KST)) is False
    assert is_damine_lockout_window_kst(datetime(2026, 12, 20, 20, 55, 0, tzinfo=KST)) is True
    assert is_damine_lockout_window_kst(datetime(2026, 12, 20, 21, 1, 29, tzinfo=KST)) is True
    assert is_damine_lockout_window_kst(datetime(2026, 12, 20, 21, 1, 30, tzinfo=KST)) is False

    plan = damine_band_comment_plan(datetime(2026, 12, 20, 20, 57, 0, tzinfo=KST), {})
    assert plan is not None
    assert plan[0] == DAMINE_BAND_COMMENT_CLOSE_KEY
    assert plan[1] == BAND_PERMISSION_LEADERS
    assert plan[2] == datetime(2026, 12, 20, 21, 0, 0, tzinfo=KST)


def test_priority_chrome_lock_bypasses_when_global_lock_is_held() -> None:
    holder_entered = threading.Event()
    release_holder = threading.Event()

    def _hold() -> None:
        with acquire_global_chrome_lock():
            holder_entered.set()
            release_holder.wait(timeout=5.0)

    t = threading.Thread(target=_hold, daemon=True)
    t.start()
    assert holder_entered.wait(timeout=2.0)
    try:
        t0 = time.monotonic()
        with acquire_priority_chrome_lock(timeout_sec=0.15) as acquired:
            elapsed = time.monotonic() - t0
            assert acquired is False
            assert elapsed < 1.0
    finally:
        release_holder.set()
        t.join(timeout=2.0)


def test_tie_break_first_come_wins_and_records_tie_metadata() -> None:
    comments = [
        RawBandComment(author="먼저입찰", body="15", sequence=0),
        RawBandComment(author="나중입찰", body="15", sequence=1),
    ]
    res = resolve_live_damine_winner(comments, expected_comment_count=2)
    assert res["has_winner"] is True
    assert res["buyer_nickname"] == "먼저입찰"
    assert res["winning_price_krw"] == 15_000
    assert res["needs_review"] is False
    assert res["tie_detected"] is True
    assert res["tied_bidders"] == ["먼저입찰", "나중입찰"]
    assert res["tie_rule_applied"] == "FIRST_COME_FIRST_SERVED"
    assert "선착순 1순위 @먼저입찰" in res["tie_summary"]


def test_tie_with_incomplete_comments_forces_manual_review() -> None:
    comments = [
        RawBandComment(author="입찰A", body="15", sequence=0),
        RawBandComment(author="입찰B", body="15", sequence=1),
    ]
    res = resolve_live_damine_winner(comments, expected_comment_count=5)
    assert res["tie_detected"] is True
    assert res["needs_review"] is True
    assert "선착순 수동 확인" in res["review_reason"]


def test_unparseable_customer_comment_routes_to_review_instead_of_silent_skip() -> None:
    comments = [
        RawBandComment(author="손님1", body="구매 원해요!", sequence=0),
    ]
    res = resolve_live_damine_winner(comments, expected_comment_count=1)
    assert res["has_winner"] is False
    assert res["needs_review"] is True
    assert "자동 판별하지 못해" in res["review_reason"]

    res_missing = resolve_live_damine_winner([], expected_comment_count=2)
    assert res_missing["has_winner"] is False
    assert res_missing["needs_review"] is True
    assert "추출하지 못해" in res_missing["review_reason"]


def test_clockwork_next_due_uses_finish_time_preventing_starvation(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "nnos.sqlite3")
    clock = [datetime(2026, 12, 20, 14, 0, 0, tzinfo=KST)]

    slow_gear = ClockworkGear(
        gear_id="slow_gear",
        label="느린 기어",
        interval_sec=600,
        priority=1,
        uses_band_cdp=False,
        channel_scope="ledger",
    )
    other_gear = ClockworkGear(
        gear_id="other_gear",
        label="다음 기어",
        interval_sec=600,
        priority=2,
        uses_band_cdp=False,
        channel_scope="ledger",
    )
    engine = AutonomousClockworkEngine(
        db,
        SimpleNamespace(),
        gears=(slow_gear, other_gear),
        startup_grace_sec=0,
        now_provider=lambda: clock[0],
    )

    def _fake_dispatch(gear_id: str) -> tuple[str, str, bool]:
        if gear_id == "slow_gear":
            # Simulate a 25-minute execution exceeding its 10-minute interval
            clock[0] = clock[0] + timedelta(minutes=25)
        return "OK", "ok", False

    engine._dispatch_gear = _fake_dispatch  # type: ignore[method-assign]
    engine.run_gear(slow_gear)
    # Next due gear must be other_gear, NOT slow_gear again!
    picked = engine.pick_next_due_gear()
    assert picked is not None
    assert picked.gear_id == "other_gear"


def test_storage_janitor_resolves_db_path_store_root(tmp_path: Path) -> None:
    store_dir = tmp_path / "NinetyNineOS"
    db = LedgerDatabase(store_dir / "ledger" / "nnos.sqlite3")
    (store_dir / "backups_v3").mkdir(parents=True, exist_ok=True)
    (store_dir / "backups_v3" / "snap.sqlite3").write_bytes(b"x" * 2048)

    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": SimpleNamespace(db=db)})
    janitor = daemon._build_storage_janitor()
    assert store_dir in janitor.store_roots
    status = janitor.inspect()
    assert status["buckets"]["backups"]["file_count"] == 1
