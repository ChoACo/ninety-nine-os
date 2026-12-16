"""Configuration for the Main PC v3 Thin Client."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class ClientSettings:
    """Connection settings from Main PC to the 24/7 Server PC Hub."""

    server_url: str = "http://127.0.0.1:8800"
    admin_token: str = ""
    timeout_sec: float = 15.0

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> ClientSettings:
        if env_file is not None and env_file.is_file():
            load_dotenv(env_file, override=False)
        raw_url = os.getenv("NNOS_SERVER_URL", "http://127.0.0.1:8800").strip()
        url = (raw_url or "http://127.0.0.1:8800").rstrip("/")
        token = os.getenv("NNOS_ADMIN_TOKEN", "").strip()
        timeout = float(os.getenv("NNOS_CLIENT_TIMEOUT_SEC", "15.0"))
        return cls(server_url=url, admin_token=token, timeout_sec=max(2.0, timeout))