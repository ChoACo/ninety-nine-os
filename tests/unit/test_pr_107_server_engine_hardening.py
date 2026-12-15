"""Unit tests for PR-107: High-End 24/7 Server Engine Hardening."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from nnos.hub.api_server import (
    MAX_DEFAULT_JSON_BODY_BYTES,
    HubApiServer,
)
from nnos.hub.cli import _configure_hub_logging, parse_hub_args
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.media_proxy import prune_disk_thumb_cache
from nnos.hub.self_update import run_hub_self_update


def _make_runtime(root: Path) -> SimpleNamespace:
    root.mkdir(parents=True, exist_ok=True)
    ledger = root / "ledger"
    ledger.mkdir(parents=True, exist_ok=True)
    db_path = ledger / "nnos.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items(name) VALUES ('sample')")
    conn.commit()
    conn.close()
    return SimpleNamespace(
        db=SimpleNamespace(db_path=db_path),
        storage_config=SimpleNamespace(app_root=root, hot_media_root=root / "media_vault"),
    )


def test_api_server_rejects_oversized_body_with_413(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path / "store")
    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": rt})
    server = HubApiServer(daemon, host="127.0.0.1", port=0, api_token="secret-token-123456")
    host, port = server.start()
    try:
        huge = b"a" * (MAX_DEFAULT_JSON_BODY_BYTES + 1024)
        req = Request(
            f"http://{host}:{port}/api/hub/backup/run",
            data=huge,
            method="POST",
            headers={
                "Authorization": "Bearer secret-token-123456",
                "Content-Type": "application/json",
            },
        )
        with pytest.raises(HTTPError) as exc_info:
            urlopen(req, timeout=5.0)
        assert exc_info.value.code == 413
    finally:
        server.stop()


def test_api_server_rate_limits_auth_failures_with_429_and_sets_security_headers(
    tmp_path: Path,
) -> None:
    rt = _make_runtime(tmp_path / "store")
    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": rt})
    server = HubApiServer(
        daemon,
        host="127.0.0.1",
        port=0,
        api_token="valid-token-123456",
        auth_max_failures=3,
        auth_window_sec=60.0,
        auth_block_sec=60.0,
    )
    host, port = server.start()
    try:
        for expected_code in (401, 401, 429, 429):
            req = Request(
                f"http://{host}:{port}/api/stores",
                headers={
                    "Authorization": "Bearer wrong-token",
                    "CF-Connecting-IP": "203.0.113.42",
                },
            )
            with pytest.raises(HTTPError) as exc_info:
                urlopen(req, timeout=5.0)
            assert exc_info.value.code == expected_code
            assert exc_info.value.headers.get("X-Content-Type-Options") == "nosniff"
            assert exc_info.value.headers.get("X-Frame-Options") == "DENY"

        # Different IP with valid token still succeeds
        ok_req = Request(
            f"http://{host}:{port}/api/stores",
            headers={
                "Authorization": "Bearer valid-token-123456",
                "CF-Connecting-IP": "203.0.113.99",
            },
        )
        with urlopen(ok_req, timeout=5.0) as resp:
            assert resp.status == 200
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            data = json.loads(resp.read().decode("utf-8"))
            assert data["stores"] == ["ninety_nine"]
    finally:
        server.stop()


def test_self_update_rolls_back_on_verification_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()

    calls: list[list[str]] = []
    head_calls = {"count": 0}

    def fake_run_cmd(args: list[str], *, cwd: Path, timeout_sec: float, env=None):
        calls.append(args)
        if args[:2] == ["git", "rev-parse"]:
            head_calls["count"] += 1
            if "--short" in args:
                val = "aaa1111" if head_calls["count"] <= 2 else "bbb2222"
            else:
                val = "aaa1111000000000000000000000000000000000"
            return subprocess.CompletedProcess(args, 0, stdout=val + "\n", stderr="")
        if args[:2] == ["git", "pull"]:
            return subprocess.CompletedProcess(args, 0, stdout="Fast-forward\n", stderr="")
        if args[:2] == ["git", "reset"]:
            return subprocess.CompletedProcess(
                args, 0, stdout="HEAD is now at aaa1111\n", stderr=""
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("nnos.hub.self_update._run_cmd", fake_run_cmd)
    monkeypatch.setattr(
        "nnos.hub.self_update._verify_updated_hub_code",
        lambda _repo, _py: (False, "SyntaxError in daemon.py"),
    )

    restarted = {"flag": False}
    with pytest.raises(RuntimeError, match="rolled back to aaa1111"):
        run_hub_self_update(
            repo,
            on_restart=lambda: restarted.__setitem__("flag", True),
        )

    assert not restarted["flag"]
    assert any(cmd[:3] == ["git", "reset", "--hard"] for cmd in calls)


def test_prune_disk_thumb_cache_evicts_oldest_and_stale_tmp(tmp_path: Path) -> None:
    cache_dir = tmp_path / ".thumb_cache"
    cache_dir.mkdir()
    now = time.time()
    for i in range(10):
        f = cache_dir / f"thumb_{i}.jpg"
        f.write_bytes(b"x" * 200)
        os.utime(f, (now - (100 - i), now - (100 - i)))
    stale_tmp = cache_dir / "abandoned.tmp"
    stale_tmp.write_bytes(b"tmp")
    os.utime(stale_tmp, (now - 600, now - 600))

    res = prune_disk_thumb_cache(cache_dir, max_files=5, max_bytes=1024 * 1024)
    assert not stale_tmp.exists()
    assert res["removed_files"] >= 6
    assert res["remaining_files"] <= 5
    # Newest thumbnails preserved
    assert (cache_dir / "thumb_9.jpg").is_file()
    assert not (cache_dir / "thumb_0.jpg").exists()


def test_daily_backup_mirrors_to_gdrive_runs_wal_checkpoint_and_tails_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "data"
    mirror_root = tmp_path / "gdrive_backups"
    rt = _make_runtime(store_root)
    monkeypatch.setenv("NNOS_GDRIVE_BACKUP_DIR", str(mirror_root))

    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": rt})
    res = daemon.run_daily_sqlite_backup(force=True)
    assert res["ok"] is True
    store_info = res["stores"]["ninety_nine"]
    assert store_info["ok"] is True
    assert store_info["wal_checkpoint_ok"] is True
    assert Path(store_info["mirrored_to"]).is_file()

    diag = daemon.get_hub_diagnostics()
    assert diag["backup_mirror_dir"] == str(mirror_root)

    # Persistent rotating log file + /api/hub/logs/tail
    log_path = _configure_hub_logging(SimpleNamespace(app_root=store_root))  # type: ignore[arg-type]
    log_path.write_text("line1\nline2\nline3\n", encoding="utf-8")
    tail = daemon.get_hub_logs_tail(lines=2)
    assert tail["ok"] is True
    assert tail["lines"] == ["line2", "line3"]

    parsed = parse_hub_args(["--host", "0.0.0.0", "--backup-mirror-dir", str(mirror_root)])
    assert parsed.host == "0.0.0.0"
    assert parsed.backup_mirror_dir == str(mirror_root)
