"""Typed configuration loader for Ninety-Nine OS v3 Server."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


@dataclass(frozen=True, slots=True)
class StoreConfig:
    """Fixed store definition (2-store invariant: ninety_nine & damine)."""

    store_id: str
    display_name: str
    data_dir: Path
    is_damine: bool = False

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ledger" / "nnos.sqlite3"


@dataclass(frozen=True, slots=True)
class ServerSettings:
    """Runtime settings for the v3 Headless Hub Server."""

    env: str = "staging"
    dry_run: bool = True
    attach_daemon: bool = False
    host: str = "127.0.0.1"
    port: int = 8800
    max_body_bytes: int = 16 * 1024 * 1024
    auth_token: str = ""
    backup_mirror_dir: Path | None = None
    backup_retention_days: int = 14
    archive_mirror_dir: Path | None = None
    cold_archive_after_days: int = 30
    state_dir: Path = Path("logs")
    appliance_mode: bool = False
    disk_warn_free_gb: float = 15.0
    heartbeat_ping_url: str = ""
    stores: dict[str, StoreConfig] = field(default_factory=dict)

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> ServerSettings:
        if env_file is not None and env_file.is_file():
            load_dotenv(env_file, override=False)

        env = os.getenv("NNOS_ENV", "staging").strip() or "staging"
        dry_run = os.getenv("NNOS_DRY_RUN", "true").strip().lower() not in {"0", "false", "no"}
        attach_daemon = os.getenv("NNOS_ATTACH_DAEMON", "false").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        host = os.getenv("NNOS_HUB_HOST", "127.0.0.1").strip() or "127.0.0.1"
        port = int(os.getenv("NNOS_HUB_PORT", "8800"))
        auth_token = os.getenv("NNOS_ADMIN_TOKEN", "").strip()
        gdrive_root = Path(r"G:\내 드라이브")
        gdrive_ready = _safe_is_dir(gdrive_root)
        raw_mirror = (
            os.getenv("NNOS_GDRIVE_BACKUP_DIR") or os.getenv("NNOS_BACKUP_MIRROR_DIR") or ""
        ).strip()
        if raw_mirror:
            mirror_dir: Path | None = Path(raw_mirror)
        elif gdrive_ready:
            mirror_dir = gdrive_root / "NNOS_Backups"
        else:
            mirror_dir = None
        retention = max(3, int(os.getenv("NNOS_BACKUP_RETENTION_DAYS", "14")))

        raw_archive = os.getenv("NNOS_GDRIVE_ARCHIVE_DIR", "").strip()
        if raw_archive:
            archive_dir: Path | None = Path(raw_archive)
        elif gdrive_ready:
            archive_dir = gdrive_root / "NNOS_Archive"
        else:
            archive_dir = None
        cold_days = max(7, int(os.getenv("NNOS_COLD_ARCHIVE_DAYS", "30")))

        main_dir = Path(os.getenv("NNOS_DATA_MAIN", r"D:\OS\staging_v3\data"))
        damine_dir = Path(os.getenv("NNOS_DATA_DAMINE", r"D:\OS\staging_v3\data_damine"))
        state_dir = Path(os.getenv("NNOS_V3_STATE_DIR", str(main_dir / "v3_state")))
        appliance_mode = os.getenv("NNOS_APPLIANCE_MODE", "false").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        try:
            disk_warn_free_gb = max(1.0, float(os.getenv("NNOS_DISK_WARN_FREE_GB", "15.0")))
        except ValueError:
            disk_warn_free_gb = 15.0
        heartbeat_ping_url = os.getenv("NNOS_HEARTBEAT_PING_URL", "").strip()

        stores = {
            "ninety_nine": StoreConfig(
                store_id="ninety_nine",
                display_name="나인티나인",
                data_dir=main_dir,
                is_damine=False,
            ),
            "damine": StoreConfig(
                store_id="damine",
                display_name="다미네옷가게",
                data_dir=damine_dir,
                is_damine=True,
            ),
        }
        return cls(
            env=env,
            dry_run=dry_run,
            attach_daemon=attach_daemon,
            host=host,
            port=port,
            auth_token=auth_token,
            backup_mirror_dir=mirror_dir,
            backup_retention_days=retention,
            archive_mirror_dir=archive_dir,
            cold_archive_after_days=cold_days,
            state_dir=state_dir,
            appliance_mode=appliance_mode,
            disk_warn_free_gb=disk_warn_free_gb,
            heartbeat_ping_url=heartbeat_ping_url,
            stores=stores,
        )
