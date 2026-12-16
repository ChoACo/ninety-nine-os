"""Zero-Qt remote self-update runner for the 24/7 Headless Laptop Hub (PR-96 / PR-107)."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

_VERIFY_FILES = (
    "src/nnos/hub/daemon.py",
    "src/nnos/hub/api_server.py",
    "src/nnos/hub/auth_tokens.py",
    "src/nnos/hub/web_push.py",
    "src/nnos/hub/cli.py",
    "src/nnos/hub/self_update.py",
    "src/nnos/hub/media_proxy.py",
    "src/nnos/hub/sync_client.py",
    "src/nnos/hub/event_bus.py",
    "src/nnos/hub/embedded_bridge.py",
    "src/nnos/ledger/mobile_band_repo.py",
    "src/nnos/ledger/mobile_pickup_repo.py",
    "src/nnos/ledger/mobile_rotation_repo.py",
)

_VERIFY_IMPORT_SNIPPET = (
    "import nnos.hub.daemon, nnos.hub.api_server, "
    "nnos.hub.auth_tokens, nnos.hub.web_push, nnos.hub.cli, nnos.hub.self_update, "
    "nnos.hub.event_bus, nnos.hub.embedded_bridge, "
    "nnos.ledger.mobile_band_repo, nnos.ledger.mobile_pickup_repo, nnos.ledger.mobile_rotation_repo"
)


def _run_cmd(
    args: list[str],
    *,
    cwd: Path,
    timeout_sec: float,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
        env=env,
    )


def _git_head(repo_dir: Path, *, short: bool = True) -> str:
    cmd = ["git", "rev-parse", "--short", "HEAD"] if short else ["git", "rev-parse", "HEAD"]
    for attempt in range(2):
        try:
            res = _run_cmd(cmd, cwd=repo_dir, timeout_sec=30.0)
            return res.stdout.strip() if res.returncode == 0 else ""
        except subprocess.TimeoutExpired:
            if attempt == 1:
                raise
    return ""


def _git_short_head(repo_dir: Path) -> str:
    return _git_head(repo_dir, short=True)


def _requirements_changed(repo_dir: Path, before: str, after: str) -> bool:
    if not before or not after or before == after:
        return False
    res = _run_cmd(
        ["git", "diff", "--name-only", before, after],
        cwd=repo_dir,
        timeout_sec=30.0,
    )
    if res.returncode != 0:
        return False
    changed_files = {line.strip() for line in res.stdout.splitlines() if line.strip()}
    return "requirements-hub.txt" in changed_files


def _verify_updated_hub_code(repo_dir: Path, python_exe: Path) -> tuple[bool, str]:
    """Run syntax (py_compile) and module import smoke tests before restarting the 24/7 Hub."""
    py = str(python_exe)
    existing_files = [str(repo_dir / rel) for rel in _VERIFY_FILES if (repo_dir / rel).is_file()]
    if existing_files:
        compile_res = _run_cmd(
            [py, "-m", "py_compile", *existing_files],
            cwd=repo_dir,
            timeout_sec=30.0,
        )
        if compile_res.returncode != 0:
            detail = (compile_res.stderr or compile_res.stdout or "py_compile failed").strip()
            return False, f"py_compile failed: {detail}"

    env = dict(os.environ)
    src_path = str(repo_dir / "src")
    prev_pypath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{prev_pypath}" if prev_pypath else src_path
    import_res = _run_cmd(
        [py, "-c", "import nnos.hub.self_update as _su; exec(_su._VERIFY_IMPORT_SNIPPET)"],
        cwd=repo_dir,
        timeout_sec=30.0,
        env=env,
    )
    if import_res.returncode != 0:
        detail = (import_res.stderr or import_res.stdout or "hub import check failed").strip()
        return False, f"import smoke check failed: {detail}"
    return True, ""


def run_hub_self_update(
    repo_dir: Path,
    *,
    force_restart: bool = False,
    on_restart: Callable[[], None] | None = None,
    restart_delay_sec: float = 0.8,
    python_exe: Path | None = None,
    verify_code: bool = True,
) -> dict[str, Any]:
    """Pull fast-forward commits, verify hub code (rollback on failure), and restart."""
    resolved = Path(repo_dir).resolve()
    if not (resolved / ".git").exists():
        raise RuntimeError(f"Not a git repository: {resolved}")

    before_full = _git_head(resolved, short=False)
    before = _git_head(resolved, short=True)
    pull = _run_cmd(["git", "pull", "--ff-only"], cwd=resolved, timeout_sec=45.0)
    if pull.returncode != 0:
        detail = (pull.stderr or pull.stdout or "git pull failed").strip()
        raise RuntimeError(f"git pull failed: {detail}")

    after = _git_head(resolved, short=True)
    updated = bool(before and after and before != after)
    py_path = Path(python_exe) if python_exe is not None else Path(sys.executable)

    reqs_reinstalled = False
    reqs_file = resolved / "requirements-hub.txt"
    if updated and reqs_file.is_file() and _requirements_changed(resolved, before, after):
        pip_res = _run_cmd(
            [str(py_path), "-m", "pip", "install", "-r", str(reqs_file), "--quiet"],
            cwd=resolved,
            timeout_sec=180.0,
        )
        if pip_res.returncode != 0:
            detail = (pip_res.stderr or pip_res.stdout or "pip install failed").strip()
            if before_full:
                _run_cmd(["git", "reset", "--hard", before_full], cwd=resolved, timeout_sec=15.0)
            raise RuntimeError(
                f"requirements-hub.txt install failed (rolled back to {before}): {detail}"
            )
        reqs_reinstalled = True

    verified = False
    if updated and verify_code:
        ok, verify_err = _verify_updated_hub_code(resolved, py_path)
        if not ok:
            if before_full:
                _run_cmd(["git", "reset", "--hard", before_full], cwd=resolved, timeout_sec=15.0)
            raise RuntimeError(
                f"Self-update verification failed; rolled back to {before}: {verify_err}"
            )
        verified = True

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
        "verified": verified,
        "requirements_reinstalled": reqs_reinstalled,
        "restarting": restarting,
        "git_output": (pull.stdout or "").strip(),
    }


__all__ = ["run_hub_self_update"]
