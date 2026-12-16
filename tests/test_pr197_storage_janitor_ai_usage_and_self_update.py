"""PR-197: Storage janitor LRU/age cleanup, AI usage telemetry, and self-update git retry."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from nnos.hub import self_update
from nnos.hub.storage_janitor import HubStorageJanitor, StorageJanitorPolicy
from nnos.ledger.ai_usage_summary import read_ai_usage_summary

KST = timezone(timedelta(hours=9))


def test_storage_janitor_evicts_old_and_oversized_but_protects_sqlite_and_hub_log(
    tmp_path: Path,
) -> None:
    hub_fetched = tmp_path / "hub_fetched"
    logs_dir = tmp_path / "logs"
    backups_dir = tmp_path / "backups"
    hub_fetched.mkdir()
    logs_dir.mkdir()
    backups_dir.mkdir()

    # Old cache file (> 30d) must be evicted
    old_img = hub_fetched / "old.jpg"
    old_img.write_bytes(b"x" * 4096)
    old_ts = time.time() - (40 * 86400)
    os.utime(old_img, (old_ts, old_ts))

    # Fresh cache file must survive
    fresh_img = hub_fetched / "fresh.jpg"
    fresh_img.write_bytes(b"y" * 2048)

    # Protected active hub.log and sqlite DB must NEVER be deleted even if old
    active_log = logs_dir / "hub.log"
    active_log.write_text("active log", encoding="utf-8")
    os.utime(active_log, (old_ts, old_ts))
    rotated_log = logs_dir / "hub.log.1"
    rotated_log.write_text("old rotated log", encoding="utf-8")
    os.utime(rotated_log, (old_ts, old_ts))

    # 5 backup snapshots with keep_backup_snapshots=3 -> 2 oldest deleted
    for idx in range(5):
        snap = backups_dir / f"snap_{idx}.zip"
        snap.write_bytes(b"z" * 1024)
        t = time.time() - ((5 - idx) * 3600)
        os.utime(snap, (t, t))

    policy = StorageJanitorPolicy(
        hub_fetched_max_mb=10.0,
        hub_fetched_max_age_days=30.0,
        logs_max_mb=10.0,
        logs_max_age_days=14.0,
        keep_backup_snapshots=3,
    )
    janitor = HubStorageJanitor(tmp_path, policy=policy)
    info = janitor.inspect()
    assert info["buckets"]["hub_fetched"]["file_count"] == 2
    assert info["disk_total_gb"] > 0

    res = janitor.cleanup(dry_run=False)
    assert res["ok"] is True
    assert not old_img.exists()
    assert fresh_img.exists()
    assert active_log.exists()
    assert not rotated_log.exists()
    assert len(list(backups_dir.iterdir())) == 3
    assert res["removed_files"] == 4


def test_read_ai_usage_summary_aggregates_today_7d_30d_and_caches() -> None:
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE api_usage_log (
            usage_id TEXT PRIMARY KEY,
            week_key_kst TEXT NOT NULL,
            bucket TEXT NOT NULL,
            sku_id TEXT,
            role TEXT NOT NULL,
            requested_model TEXT NOT NULL,
            actual_model TEXT,
            budget_mode TEXT NOT NULL,
            settlement_status TEXT NOT NULL,
            cache_key TEXT,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            reserved_micro_usd INTEGER NOT NULL DEFAULT 0,
            actual_micro_usd INTEGER NOT NULL DEFAULT 0,
            latency_ms INTEGER NOT NULL DEFAULT 0,
            error_detail TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            settled_at TEXT
        );
        CREATE TABLE ai_response_cache (
            cache_key TEXT PRIMARY KEY,
            role TEXT NOT NULL,
            model_id TEXT NOT NULL,
            response_json TEXT NOT NULL,
            hit_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            last_hit_at TEXT
        );
        """
    )
    now = datetime(2026, 12, 16, 10, 0, tzinfo=KST)
    conn.execute(
        """
        INSERT INTO api_usage_log
        (usage_id, week_key_kst, bucket, role, requested_model, actual_model,
         budget_mode, settlement_status, prompt_tokens, completion_tokens,
         actual_micro_usd, created_at)
        VALUES
        ('u1', '2026-W51', 'intake', 'writing', 'google/gemini-2.5-flash',
         'google/gemini-2.5-flash', 'NORMAL', 'SETTLED',
         1000, 500, 5000, '2026-12-16T09:00:00+09:00'),
        ('u2', '2026-W51', 'intake', 'writing', 'google/gemini-2.5-flash',
         'google/gemini-2.5-flash', 'CACHE_HIT', 'SETTLED', 0, 0, 0, '2026-12-16T09:10:00+09:00'),
        ('u3', '2026-W50', 'ops', 'writing', 'google/gemini-2.5-flash',
         'google/gemini-2.5-flash', 'NORMAL', 'SETTLED',
         2000, 1000, 10000, '2026-12-12T09:00:00+09:00'),
        ('u4', '2026-W48', 'ops', 'writing', 'google/gemini-2.5-flash',
         'google/gemini-2.5-flash', 'NORMAL', 'SETTLED',
         3000, 1000, 20000, '2026-11-25T09:00:00+09:00')
        """
    )
    conn.execute(
        """
        INSERT INTO ai_response_cache
        (cache_key, role, model_id, response_json, hit_count, created_at)
        VALUES ('k1', 'writing', 'google/gemini-2.5-flash', '{}', 7, '2026-12-16T09:00:00+09:00')
        """
    )

    summary = read_ai_usage_summary(conn, now_kst=now, usd_to_krw=1400.0)
    assert summary["today"]["calls"] == 2
    assert summary["today"]["cache_hits"] == 1
    assert summary["today"]["cache_hit_pct"] == 50.0
    assert summary["today"]["total_tokens"] == 1500
    assert summary["today"]["cost_krw"] == 7
    assert summary["last_7d"]["calls"] == 3
    assert summary["last_30d"]["calls"] == 4
    assert summary["cache_stats"]["response_cache_entries"] == 1
    assert summary["cache_stats"]["response_cache_hits"] == 7


def test_self_update_git_head_retries_once_on_timeout(tmp_path: Path) -> None:
    calls = {"n": 0}

    def _flaky_run(cmd, *, cwd, timeout_sec, env=None):
        calls["n"] += 1
        assert timeout_sec >= 30.0
        if calls["n"] == 1:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout_sec)
        return subprocess.CompletedProcess(cmd, 0, stdout="abc1234\n", stderr="")

    with patch.object(self_update, "_run_cmd", side_effect=_flaky_run):
        assert self_update._git_head(tmp_path, short=True) == "abc1234"
    assert calls["n"] == 2


def test_admin_system_tab_renders_ai_usage_and_storage_cleanup_controls() -> None:
    app_js = Path("src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert "/api/hub/storage/status" in app_js
    assert "/api/hub/ai-usage/summary" in app_js
    assert 'id="hubStorageCleanupBtn"' in app_js
    assert "/api/hub/storage/cleanup" in app_js

    idx_html = Path("src/nnos/hub/web/admin/index.html").read_text(encoding="utf-8")
    assert "/admin/app.js?v=197" in idx_html

    sw_js = Path("src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert 'const SHELL_CACHE = "nnos-shell-v4-zl"' in sw_js
