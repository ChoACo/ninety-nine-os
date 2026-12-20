"""Regression tests for Autonomous OS hardening (Clockwork, AI Drift, Scheduler, Daemon)."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from nnos.domain.entities import KST
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.event_bus import HubEventBus
from nnos.ledger.connection import LedgerDatabase
from nnos.orchestrator.autonomous_os import diagnose_store_drift
from nnos.orchestrator.clockwork_engine import (
    AutonomousClockworkEngine,
    is_in_damine_band_lockout,
)
from nnos.v3_server.config import ServerSettings, StoreConfig
from nnos.v3_server.db import DatabaseRegistry
from nnos.v3_server.job_queue import SerialJobQueue
from nnos.v3_server.notifications import NotificationStore
from nnos.v3_server.scheduler import MaintenanceScheduler
from nnos.v3_server.security import AuthRateLimiter


def _make_ledger(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    return db


def _insert_sku(
    db: LedgerDatabase,
    sku_id: str,
    *,
    state: str = "LISTED",
    attrs: dict | None = None,
    listing_status: str = "ACTIVE",
    remote_id: str = "bj-100",
) -> None:
    now = "2026-12-21T01:00:00+09:00"
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, title, base_list_price_krw, state,
                attributes_json, sourced_at, updated_at
            )
            VALUES (?, ?, ?, ?, 39000, ?, ?, ?, ?);
            """,
            (sku_id, sku_id, sku_id, f"Test {sku_id}", state, json.dumps(attrs or {}), now, now),
        )
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, remote_listing_id,
                listing_status, listed_price_krw, updated_at
            )
            VALUES (?, ?, 'bunjang', ?, ?, 39000, ?);
            """,
            (f"lst-{sku_id}", sku_id, remote_id, listing_status, now),
        )


def test_bunjang_dirty_push_reports_error_and_backoff_on_failure(tmp_path: Path) -> None:
    db = _make_ledger(tmp_path)
    _insert_sku(db, "SKU-DIRTY-1", attrs={"bunjang_dirty_fields": ["price"]})
    now_dt = datetime(2026, 12, 21, 2, 0, 0, tzinfo=KST)
    runtime = SimpleNamespace(
        db=db,
        push_bunjang_updates=lambda ids: {
            "applied_count": 0,
            "failed_count": len(ids),
            "skipped_count": 0,
        },
    )
    engine = AutonomousClockworkEngine(
        db,
        runtime,
        startup_grace_sec=0,
        now_provider=lambda: now_dt,
    )
    dirty_gear = next(g for g in engine._gears if g.gear_id == "bunjang_dirty_push")
    res = engine.run_gear(dirty_gear, now=now_dt)
    assert res.status == "ERROR"
    assert res.mutated is False
    expected_until = now_dt + timedelta(seconds=dirty_gear.error_backoff_sec)
    assert engine._last_error_until["bunjang_dirty_push"] == expected_until


def test_fast_track_suppresses_identical_noop_loop_and_skips_unlinked_band(
    tmp_path: Path,
) -> None:
    db = _make_ledger(tmp_path)
    now_dt = datetime(2026, 12, 21, 2, 0, 0, tzinfo=KST)
    fake_snap = SimpleNamespace(
        total_skus=0,
        active_skus=0,
        sold_skus=0,
        both=0,
        bunjang_only=0,
        unlisted=0,
        unlinked_band_posts=3,
        band_reserved_synced_at="",
    )
    with patch("nnos.orchestrator.autonomous_os.read_store_snapshot", return_value=fake_snap):
        diag = diagnose_store_drift(db, now=now_dt)
    assert diag.unlinked_band_posts == 3
    assert diag.recommended_gear_id == ""

    _insert_sku(db, "SKU-DIRTY-LOOP", attrs={"bunjang_dirty_fields": ["title"]})
    diag2 = diagnose_store_drift(db, now=now_dt)
    assert diag2.bunjang_dirty_count == 1
    assert diag2.recommended_gear_id == "bunjang_dirty_push"

    runtime = SimpleNamespace(
        db=db,
        push_bunjang_updates=lambda ids: {
            "applied_count": 0,
            "failed_count": 0,
            "skipped_count": len(ids),
        },
    )
    engine = AutonomousClockworkEngine(
        db,
        runtime,
        startup_grace_sec=0,
        now_provider=lambda: now_dt,
    )
    for g in engine._gears:
        engine._next_due[g.gear_id] = now_dt + timedelta(seconds=600)
    picked1 = engine.pick_next_due_gear(now=now_dt + timedelta(seconds=10))
    assert picked1 is not None and picked1.gear_id == "bunjang_dirty_push"
    res = engine.run_gear(picked1, now=now_dt + timedelta(seconds=10))
    assert res.status == "NOOP"

    # Even after 95s (>90s cooldown), identical drift must NOT fast-track before interval_sec.
    picked2 = engine.pick_next_due_gear(now=now_dt + timedelta(seconds=105))
    assert picked2 is None


def test_diagnose_includes_bunjang_remote_absent_without_fast_track(tmp_path: Path) -> None:
    db = _make_ledger(tmp_path)
    _insert_sku(
        db,
        "SKU-ABSENT-1",
        attrs={"bunjang_remote_absent": True},
        listing_status="RECONCILE_REQUIRED",
    )
    diag = diagnose_store_drift(db, now=datetime(2026, 12, 21, 2, 0, 0, tzinfo=KST))
    assert diag.bunjang_remote_absent_count == 1
    assert diag.health_score < 100
    assert diag.recommended_gear_id == ""
    assert "원격 미존재" in diag.policy_reason


def test_lockout_unified_and_job_queue_message_matches() -> None:
    lock_dt = datetime(2026, 12, 21, 20, 56, 0, tzinfo=KST)
    assert is_in_damine_band_lockout("ninety_nine", lock_dt) is True
    assert is_in_damine_band_lockout("damine", lock_dt) is True

    jq = SerialJobQueue(HubEventBus(), now_fn=lambda: lock_dt)
    try:
        jq.enqueue(store_id="ninety_nine", job_type="band_scan")
        raise AssertionError("Expected lockout RuntimeError")
    except RuntimeError as exc:
        assert "20:55:00~21:01:30" in str(exc)


def test_daemon_acquires_both_locks_for_bunjang_sold_sync_and_exposes_running_label(
    tmp_path: Path,
) -> None:
    db = _make_ledger(tmp_path)
    observed: dict[str, object] = {}

    class _FakeRuntime:
        def __init__(self) -> None:
            self.db = db

        def run_bunjang_sync_sold(self) -> dict:
            observed["active_label_during_run"] = daemon.get_clockwork_status("ninety_nine")[
                "telemetry"
            ]["state"]
            return {"newly_sold_count": 0}

        def sync_bunjang_live_listings(self) -> dict:
            return {"visible_count": 0, "hidden_count": 0, "sold_detected_count": 0}

    rt = _FakeRuntime()
    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": rt}, tick_interval_sec=5.0)
    engine = daemon._engines["ninety_nine"]
    engine._startup_grace_sec = 0

    both_gear = next(g for g in engine._gears if g.gear_id == "bunjang_sold_sync")
    keys = daemon._gear_session_lock_keys("ninety_nine", both_gear)
    assert ("ninety_nine", "bunjang", "default") in keys
    assert ("ninety_nine", "band", "default") in keys

    # If Band lock is held by another thread (user), tick_store_once must yield cleanly.
    band_lock = daemon._get_channel_session_lock("ninety_nine", "band", "default")
    for g in engine._gears:
        engine._next_due[g.gear_id] = datetime(2026, 12, 21, 3, 0, 0, tzinfo=KST)
    engine._next_due["bunjang_sold_sync"] = datetime(2026, 12, 21, 1, 0, 0, tzinfo=KST)

    locked = threading.Event()
    release = threading.Event()

    def _hold_band() -> None:
        with band_lock:
            locked.set()
            release.wait(timeout=5.0)

    holder = threading.Thread(target=_hold_band, daemon=True)
    holder.start()
    assert locked.wait(timeout=2.0)
    try:
        assert daemon.tick_store_once("ninety_nine") is None
    finally:
        release.set()
        holder.join(timeout=2.0)

    res = daemon.trigger_gear("ninety_nine", "bunjang_sold_sync")
    assert res["status"] == "OK"
    assert observed.get("active_label_during_run") == "RUNNING"
    assert daemon.get_clockwork_status("ninety_nine")["telemetry"]["state"] != "RUNNING"


def test_scheduler_does_not_mark_today_done_when_backup_fails(tmp_path: Path) -> None:
    store_dir = tmp_path / "ninety_nine"
    store_dir.mkdir()
    settings = ServerSettings(
        env="staging",
        dry_run=False,
        auth_token="test-token",
        state_dir=tmp_path / "state",
        stores={
            "ninety_nine": StoreConfig(
                store_id="ninety_nine",
                display_name="나인티나인",
                data_dir=store_dir,
                is_damine=False,
            )
        },
    )
    sched = MaintenanceScheduler(
        settings,
        DatabaseRegistry(settings.stores),
        AuthRateLimiter(),
        NotificationStore(settings.state_dir / "notif.json"),
    )
    summary = sched.run_all_backups_now()
    assert summary["ok"] is False
    assert sched._last_backup_date is None

    # Simulate _loop one-shot check at 04:00 KST with failing backup -> _last_backup_date stays None
    fake_now = datetime(2026, 12, 21, 4, 5, 0, tzinfo=KST)
    with (
        patch("nnos.v3_server.scheduler.datetime") as mock_dt,
        patch.object(sched._stop_event, "wait", side_effect=[False, True]),
    ):
        mock_dt.now.return_value = fake_now
        sched._loop()
    assert sched._last_backup_date is None
    assert sched._last_backup_attempt_mono > 0.0
