"""Zero-Qt remote self-update runner for the 24/7 Headless Laptop Hub (PR-96)."""

from __future__ import annotations

import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any


def _run_cmd(args: list[str], *, cwd: Path, timeout_sec: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )


def _git_short_head(repo_dir: Path) -> str:
    res = _run_cmd(["git", "rev-parse", "--short", "HEAD"], cwd=repo_dir, timeout_sec=10.0)
    return res.stdout.strip() if res.returncode == 0 else ""


def _requirements_changed(repo_dir: Path, before: str, after: str) -> bool:
    if not before or not after or before == after:
        return False
    res = _run_cmd(
        ["git", "diff", "--name-only", before, after],
        cwd=repo_dir,
        timeout_sec=10.0,
    )
    if res.returncode != 0:
        return False
    changed_files = {line.strip() for line in res.stdout.splitlines() if line.strip()}
    return "requirements-hub.txt" in changed_files


def run_hub_self_update(
    repo_dir: Path,
    *,
    force_restart: bool = False,
    on_restart: Callable[[], None] | None = None,
    restart_delay_sec: float = 0.8,
    python_exe: Path | None = None,
) -> dict[str, Any]:
    """Pull latest fast-forward commits, refresh hub deps if needed, and schedule clean restart."""
    resolved = Path(repo_dir).resolve()
    if not (resolved / ".git").exists():
        raise RuntimeError(f"Not a git repository: {resolved}")

    before = _git_short_head(resolved)
    pull = _run_cmd(["git", "pull", "--ff-only"], cwd=resolved, timeout_sec=45.0)
    if pull.returncode != 0:
        detail = (pull.stderr or pull.stdout or "git pull failed").strip()
        raise RuntimeError(f"git pull failed: {detail}")

    after = _git_short_head(resolved)
    updated = bool(before and after and before != after)

    reqs_reinstalled = False
    reqs_file = resolved / "requirements-hub.txt"
    if updated and reqs_file.is_file() and _requirements_changed(resolved, before, after):
        py = str(python_exe or Path(sys.executable))
        pip_res = _run_cmd(
            [py, "-m", "pip", "install", "-r", str(reqs_file), "--quiet"],
            cwd=resolved,
            timeout_sec=180.0,
        )
        if pip_res.returncode != 0:
            detail = (pip_res.stderr or pip_res.stdout or "pip install failed").strip()
            raise RuntimeError(f"requirements-hub.txt install failed: {detail}")
        reqs_reinstalled = True

    restarting = bool((updated or force_restart) and callable(on_restart))
    if restarting and on_restart is not None:
        timer = threading.Timer(max(0.05, float(restart_delay_sec)), on_restart)
        timer.daemon = True
        timer.start()

    return {
        "ok": True,
        "before_commit": before,
        "after_commit": after,
        "updated": updated,
        "requirements_reinstalled": reqs_reinstalled,
        "restarting": restarting,
        "git_output": (pull.stdout or "").strip(),
    }


__all__ = ["run_hub_self_update"]
