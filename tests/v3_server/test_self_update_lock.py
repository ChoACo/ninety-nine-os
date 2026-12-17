"""Tests for self_update concurrency lock and stale .git/index.lock cleanup."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from nnos.v3_server import self_update


def test_clear_stale_git_index_lock(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir(parents=True)
    lock_file = git_dir / "index.lock"
    lock_file.write_text("locked", encoding="utf-8")

    # Fresh lock must not be removed
    assert self_update._clear_stale_git_index_lock(tmp_path, max_age_sec=120.0) is False
    assert lock_file.is_file()

    # Stale lock (>120s) must be removed
    old_ts = time.time() - 300.0
    os.utime(lock_file, (old_ts, old_ts))
    assert self_update._clear_stale_git_index_lock(tmp_path, max_age_sec=120.0) is True
    assert not lock_file.exists()


def test_run_v3_self_update_serializes_concurrent_calls(monkeypatch, tmp_path: Path) -> None:
    active = 0
    max_active = 0
    guard = threading.Lock()

    monkeypatch.setattr(self_update, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(self_update, "_git_head", lambda _repo: "abc1234")

    def _fake_run(args, *, cwd, timeout=60.0):
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.03)
        with guard:
            active -= 1
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(self_update, "_run", _fake_run)

    results: list[dict] = []
    threads = [
        threading.Thread(target=lambda: results.append(self_update.run_v3_self_update()))
        for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert max_active == 1
    assert len(results) == 3
    assert all(r["ok"] is True for r in results)
