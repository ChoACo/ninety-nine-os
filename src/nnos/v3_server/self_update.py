"""Safe remote self-update runner for Ninety-Nine OS v3 Server."""

from __future__ import annotations

import _thread
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("nnos.v3_server.self_update")

_TASK_NAME = "NinetyNineOS_v3_24x7_Hub"
_UPDATE_LOCK = threading.Lock()


def _clear_stale_git_index_lock(repo: Path, *, max_age_sec: float = 120.0) -> bool:
    """Remove a stale .git/index.lock left by an interrupted git process."""
    lock_file = repo / ".git" / "index.lock"
    if not lock_file.is_file():
        return False
    try:
        age = time.time() - lock_file.stat().st_mtime
    except OSError:
        return False
    if age < max_age_sec:
        return False
    try:
        lock_file.unlink(missing_ok=True)
        logger.warning("Removed stale .git/index.lock (age=%.1fs)", age)
        return True
    except OSError as exc:
        logger.warning("Failed to remove stale .git/index.lock: %s", exc)
        return False


def _server_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _repo_root() -> Path:
    """Locate the enclosing git repository root (monorepo-aware)."""
    here = Path(__file__).resolve()
    for candidate in (here.parents[3], here.parents[4], *here.parents[5:]):
        if (candidate / ".git").exists():
            return candidate
    return here.parents[3]


def _default_update_branch(repo: Path | None = None) -> str:
    explicit = os.getenv("NNOS_UPDATE_BRANCH", "").strip()
    if explicit:
        return explicit
    if repo is not None:
        head_file = repo / ".git" / "HEAD"
        if head_file.is_file():
            try:
                raw = head_file.read_text(encoding="utf-8").strip()
                prefix = "ref: refs/heads/"
                if raw.startswith(prefix):
                    branch = raw[len(prefix) :].strip()
                    if branch:
                        return branch
            except OSError:
                pass
    return "main"


def _run(
    args: list[str],
    *,
    cwd: Path,
    timeout: float = 60.0,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=env,
    )


def _git_head(repo: Path) -> str:
    res = _run(["git", "rev-parse", "HEAD"], cwd=repo, timeout=15.0)
    return res.stdout.strip() if res.returncode == 0 else ""


def _verify_v3_imports(repo: Path) -> tuple[bool, str]:
    server_dir = repo / "os-server" if (repo / "os-server" / "src").is_dir() else _server_root()
    env = dict(os.environ)
    src_path = str(server_dir / "src")
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{existing_pp}" if existing_pp else src_path
    res = _run(
        [sys.executable, "-c", "import nnos.v3_server.app; print('V3_IMPORT_OK')"],
        cwd=server_dir,
        timeout=30.0,
        env=env,
    )
    if res.returncode == 0 and "V3_IMPORT_OK" in res.stdout:
        return True, "ok"
    detail = (res.stderr or res.stdout or "unknown import error").strip()
    return False, detail[-400:]


def _graceful_self_exit() -> None:
    """Trigger FastAPI/uvicorn lifespan shutdown cleanly before fast hard-exit fallback."""
    fallback = threading.Timer(2.5, lambda: os._exit(42))
    fallback.daemon = True
    fallback.start()
    try:
        _thread.interrupt_main(signal.SIGINT)
    except Exception:
        try:
            os.kill(os.getpid(), signal.SIGINT)
        except Exception:
            os._exit(42)


def _schedule_detached_restart(repo: Path, port: int) -> None:
    """Exit cleanly after 0.6s; supervisor restarts immediately or Task Scheduler relaunches."""
    del port
    if os.getenv("NNOS_SUPERVISOR_MANAGED", "").strip() != "1":
        cmd_line = f"timeout /t 4 /nobreak >nul && schtasks /run /tn {_TASK_NAME}"
        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
            )
        subprocess.Popen(
            ["cmd.exe", "/c", cmd_line],
            cwd=str(repo),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    timer = threading.Timer(0.6, _graceful_self_exit)
    timer.daemon = True
    timer.start()


def run_v3_self_update(
    *,
    branch: str | None = None,
    port: int = 8799,
    force_restart: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Pull latest v3 code, verify imports (auto-rollback on error), and restart."""
    repo = _repo_root()
    clean_branch = str(branch or _default_update_branch(repo)).strip()
    if not clean_branch or clean_branch.startswith("-") or not re.fullmatch(
        r"[A-Za-z0-9._/-]{1,64}", clean_branch
    ):
        return {
            "ok": False,
            "updated": False,
            "error": f"허용되지 않는 브랜치 이름입니다: {branch!r}",
        }
    if not force_restart:
        from nnos.domain.damine_lockout import is_damine_lockout_window_kst

        if is_damine_lockout_window_kst():
            return {
                "ok": False,
                "updated": False,
                "error": "다미네 9시/22시 마감 보호 구간에는 자동 업데이트 재기동을 차단합니다.",
            }
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "branch": clean_branch,
            "updated": False,
            "restarting": False,
            "message": "dry_run 모드: 실제 git pull 및 재기동을 건너뛰었습니다.",
        }

    with _UPDATE_LOCK:
        _clear_stale_git_index_lock(repo)
        before = _git_head(repo)
        fetch = _run(["git", "fetch", "origin", clean_branch], cwd=repo, timeout=45.0)
        if fetch.returncode != 0:
            return {
                "ok": False,
                "updated": False,
                "before": before[:7],
                "error": (fetch.stderr or fetch.stdout).strip()[-400:],
            }

        pull = _run(
            ["git", "pull", "--ff-only", "origin", clean_branch], cwd=repo, timeout=45.0
        )
        if pull.returncode != 0:
            return {
                "ok": False,
                "updated": False,
                "before": before[:7],
                "error": (pull.stderr or pull.stdout).strip()[-400:],
            }

        after = _git_head(repo)
        changed = bool(before and after and before != after)
        if not changed and not force_restart:
            return {
                "ok": True,
                "updated": False,
                "restarting": False,
                "before": before[:7],
                "after": after[:7],
                "message": "이미 최신 v3 커밋입니다.",
            }

        ok_imp, imp_msg = _verify_v3_imports(repo)
        if not ok_imp:
            if changed and before:
                _run(["git", "reset", "--hard", before], cwd=repo, timeout=20.0)
            return {
                "ok": False,
                "updated": False,
                "rolled_back": changed,
                "before": before[:7],
                "after": after[:7],
                "error": f"임포트 검증 실패로 자동 롤백됨: {imp_msg}",
            }

        logger.info(
            "Self-update verified (%s -> %s). Exiting in 1s for Task Scheduler relaunch.",
            before[:7],
            after[:7],
        )
        _schedule_detached_restart(repo, port=port)
        return {
            "ok": True,
            "updated": changed,
            "restarting": True,
            "before": before[:7],
            "after": after[:7],
            "message": "업데이트 검증 완료. 잠시 후 v3 서버가 자동 재기동됩니다.",
        }
