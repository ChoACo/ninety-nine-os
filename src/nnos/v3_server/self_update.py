"""Safe remote self-update runner for Ninety-Nine OS v3 Server."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("nnos.v3_server.self_update")

_TASK_NAME = "NinetyNineOS_v3_24x7_Hub"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _run(args: list[str], *, cwd: Path, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _git_head(repo: Path) -> str:
    res = _run(["git", "rev-parse", "HEAD"], cwd=repo, timeout=15.0)
    return res.stdout.strip() if res.returncode == 0 else ""


def _verify_v3_imports(repo: Path) -> tuple[bool, str]:
    res = _run(
        [sys.executable, "-c", "import nnos.v3_server.app; print('V3_IMPORT_OK')"],
        cwd=repo,
        timeout=30.0,
    )
    if res.returncode == 0 and "V3_IMPORT_OK" in res.stdout:
        return True, "ok"
    detail = (res.stderr or res.stdout or "unknown import error").strip()
    return False, detail[-400:]


def _schedule_detached_restart(repo: Path, port: int) -> None:
    """Spawn a detached PowerShell helper that stops this PID and relaunches v3."""
    pid = os.getpid()
    py_exe = str(Path(sys.executable).resolve())
    env_file = str(repo / ".env.prod")
    log_dir = str(repo / "logs")
    ps_cmd = (
        f"Start-Sleep -Seconds 2; "
        f"Stop-Process -Id {pid} -Force -ErrorAction SilentlyContinue; "
        f"for ($i=0; $i -lt 20; $i++) {{ "
        f"if (-not (Get-NetTCPConnection -LocalPort {port} -State Listen "
        f"-ErrorAction SilentlyContinue)) {{ break }}; "
        f"Start-Sleep -Milliseconds 500 }}; "
        f"$t = Get-ScheduledTask -TaskName '{_TASK_NAME}' -ErrorAction SilentlyContinue; "
        f"if ($t) {{ Start-ScheduledTask -TaskName '{_TASK_NAME}' }} "
        f"else {{ Start-Process -FilePath '{py_exe}' "
        f"-ArgumentList '-m','nnos.v3_server','--env-file','{env_file}',"
        f"'--host','0.0.0.0','--port','{port}' "
        f"-WorkingDirectory '{repo}' "
        f"-RedirectStandardOutput '{log_dir}\\v3_stdout.log' "
        f"-RedirectStandardError '{log_dir}\\v3_stderr.log' "
        f"-WindowStyle Hidden }}"
    )
    creationflags = 0
    if sys.platform == "win32":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
        cwd=str(repo),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )


def run_v3_self_update(
    *,
    branch: str = "v3",
    port: int = 8799,
    force_restart: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Pull latest v3 code, verify imports (auto-rollback on error), and restart."""
    repo = _repo_root()
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "branch": branch,
            "updated": False,
            "restarting": False,
            "message": "dry_run 모드: 실제 git pull 및 재기동을 건너뛰었습니다.",
        }

    before = _git_head(repo)
    fetch = _run(["git", "fetch", "origin", branch], cwd=repo, timeout=45.0)
    if fetch.returncode != 0:
        return {
            "ok": False,
            "updated": False,
            "before": before[:7],
            "error": (fetch.stderr or fetch.stdout).strip()[-400:],
        }

    pull = _run(["git", "pull", "--ff-only", "origin", branch], cwd=repo, timeout=45.0)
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
        "Self-update verified (%s -> %s). Scheduling detached restart on port %d.",
        before[:7],
        after[:7],
        port,
    )
    _schedule_detached_restart(repo, port=port)
    return {
        "ok": True,
        "updated": changed,
        "restarting": True,
        "before": before[:7],
        "after": after[:7],
        "message": "업데이트 검증 완료. 2초 후 v3 서버가 자동 재기동됩니다.",
    }