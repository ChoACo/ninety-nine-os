"""Command-line entry point for the Ninety-Nine OS HUD and Headless Mini-PC Hub."""

from __future__ import annotations

import faulthandler
import logging
import os
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path

_CRASH_LOG_HANDLE = None


def _install_crash_diagnostics() -> None:
    """Enable native faulthandler and Python exception hooks writing to logs/crash.log."""
    global _CRASH_LOG_HANDLE
    if _CRASH_LOG_HANDLE is not None:
        return
    try:
        base_dir = Path(os.environ.get("NNOS_DATA_DIR") or Path.cwd())
        log_dir = base_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        crash_path = log_dir / "crash.log"
        handle = crash_path.open("a", encoding="utf-8", buffering=1)
        _CRASH_LOG_HANDLE = handle
        faulthandler.enable(file=handle, all_threads=True)

        def _log_exc(prefix: str, exc_type, exc_value, exc_tb) -> None:
            try:
                stamp = datetime.now().isoformat(timespec="seconds")
                handle.write(f"\n=== {stamp} {prefix} ===\n")
                traceback.print_exception(exc_type, exc_value, exc_tb, file=handle)
                handle.flush()
            except Exception as exc:
                logging.getLogger(__name__).debug("Crash log write failed: %s", exc)

        orig_sys_hook = sys.excepthook

        def _sys_hook(exc_type, exc_value, exc_tb) -> None:
            _log_exc("UNHANDLED EXCEPTION", exc_type, exc_value, exc_tb)
            orig_sys_hook(exc_type, exc_value, exc_tb)

        sys.excepthook = _sys_hook

        def _thread_hook(args: threading.ExceptHookArgs) -> None:
            _log_exc(
                f"THREAD EXCEPTION ({getattr(args.thread, 'name', 'unknown')})",
                args.exc_type,
                args.exc_value,
                args.exc_traceback,
            )

        threading.excepthook = _thread_hook
    except Exception as exc:
        logging.getLogger(__name__).debug("Crash diagnostics init skipped: %s", exc)


def _dispatch() -> int:
    _install_crash_diagnostics()
    if "--headless" in sys.argv[1:]:
        from nnos.hub.cli import main as hub_main

        filtered = [arg for arg in sys.argv[1:] if arg != "--headless"]
        return hub_main(filtered)

    from nnos.hud.app import main as hud_main

    return hud_main()


if __name__ == "__main__":
    raise SystemExit(_dispatch())
