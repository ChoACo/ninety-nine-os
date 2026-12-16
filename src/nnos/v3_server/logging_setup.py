"""Rotating file logging and safe log tail helper for v3 Server."""

from __future__ import annotations

import logging
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path


def configure_v3_logging(state_dir: Path) -> Path:
    """Attach a 10MB x 5 RotatingFileHandler under state_dir/v3_hub.log."""
    state_dir.mkdir(parents=True, exist_ok=True)
    log_file = (state_dir / "v3_hub.log").resolve()

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    already = any(
        isinstance(h, RotatingFileHandler)
        and Path(getattr(h, "baseFilename", "")).resolve() == log_file
        for h in root.handlers
    )
    if not already:
        handler = RotatingFileHandler(
            log_file,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        root.addHandler(handler)
    return log_file


def read_log_tail(log_file: Path, *, lines: int = 120) -> list[str]:
    """Return up to the last N lines of the hub log file."""
    limit = max(1, min(lines, 1000))
    if not log_file.is_file():
        return []
    with log_file.open("r", encoding="utf-8", errors="replace") as fh:
        return [line.rstrip("\r\n") for line in deque(fh, maxlen=limit)]