"""Online, verified, compressed backups for the active ledger database."""

from __future__ import annotations

import gzip
import hashlib
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from nnos.domain.entities import KST

_BACKUP_NAME = re.compile(
    r"^(?P<store>[A-Za-z0-9_-]+)_nnos_(?P<date>\d{8})_(?P<time>\d{6})\.sqlite3\.gz$"
)


@dataclass(frozen=True, slots=True)
class LedgerBackupResult:
    """Details about one successfully validated backup artifact."""

    store_id: str
    backup_path: Path
    size_bytes: int
    sha256: str
    integrity_ok: bool
    used_fallback: bool
    pruned_count: int
    created_at_kst: datetime


class LedgerBackupService:
    """Create safe SQLite online snapshots and retain recent compressed copies."""

    @classmethod
    def create_backup(
        cls,
        db_path: Path,
        *,
        store_id: str,
        target_root: Path | None,
        fallback_root: Path,
        retention_count: int = 30,
    ) -> LedgerBackupResult:
        """Snapshot the live DB, verify it, gzip it, and atomically publish it."""
        if not re.fullmatch(r"[A-Za-z0-9_-]+", store_id):
            raise ValueError("store_id는 영문자, 숫자, 밑줄, 하이픈만 사용할 수 있습니다.")
        if retention_count < 1:
            raise ValueError("retention_count는 1 이상이어야 합니다.")
        source_path = Path(db_path).expanduser()
        if not source_path.is_file():
            raise FileNotFoundError(f"원장 DB를 찾을 수 없습니다: {source_path}")

        destination_root, used_fallback = cls._destination_root(
            target_root, Path(fallback_root).expanduser(), store_id
        )
        created_at = datetime.now(KST)
        filename = f"{store_id}_nnos_{created_at:%Y%m%d_%H%M%S}.sqlite3.gz"
        final_path = destination_root / filename
        compressed_temp: Path | None = None

        with tempfile.TemporaryDirectory(prefix="nnos-ledger-backup-") as temp_dir:
            snapshot_path = Path(temp_dir) / "snapshot.sqlite3"
            try:
                with closing(
                    sqlite3.connect(str(source_path), timeout=30)
                ) as source, closing(sqlite3.connect(str(snapshot_path))) as snapshot:
                    source.backup(snapshot)
                with closing(sqlite3.connect(str(snapshot_path))) as snapshot:
                    integrity = snapshot.execute("PRAGMA quick_check;").fetchone()
                if integrity is None or integrity[0] != "ok":
                    raise sqlite3.DatabaseError(
                        f"스냅샷 무결성 검사 실패: {integrity[0] if integrity else '결과 없음'}"
                    )

                fd, temp_name = tempfile.mkstemp(
                    prefix=f".{store_id}_nnos_", suffix=".tmp", dir=destination_root
                )
                os.close(fd)
                compressed_temp = Path(temp_name)
                with snapshot_path.open("rb") as raw, gzip.open(
                    compressed_temp, "wb", compresslevel=6
                ) as compressed:
                    shutil.copyfileobj(raw, compressed)
                os.replace(compressed_temp, final_path)
                compressed_temp = None
            finally:
                if compressed_temp is not None:
                    compressed_temp.unlink(missing_ok=True)

        digest = hashlib.sha256()
        with final_path.open("rb") as artifact:
            for chunk in iter(lambda: artifact.read(1024 * 1024), b""):
                digest.update(chunk)
        pruned_count = cls._prune(destination_root, store_id, retention_count)
        return LedgerBackupResult(
            store_id=store_id,
            backup_path=final_path,
            size_bytes=final_path.stat().st_size,
            sha256=digest.hexdigest(),
            integrity_ok=True,
            used_fallback=used_fallback,
            pruned_count=pruned_count,
            created_at_kst=created_at,
        )

    @classmethod
    def run_daily_if_due(
        cls,
        db_path: Path,
        *,
        store_id: str,
        target_root: Path | None,
        fallback_root: Path,
        last_success: str | None = None,
        retention_count: int = 30,
        now: datetime | None = None,
    ) -> LedgerBackupResult | None:
        """Create at most one non-forced backup per KST calendar day."""
        if not re.fullmatch(r"[A-Za-z0-9_-]+", store_id):
            raise ValueError("store_id는 영문자, 숫자, 밑줄, 하이픈만 사용할 수 있습니다.")
        current = now or datetime.now(KST)
        if current.tzinfo is None:
            current = current.replace(tzinfo=KST)
        today = current.astimezone(KST).strftime("%Y%m%d")
        if last_success and today in last_success.replace("-", "").replace(":", ""):
            return None
        for root in (target_root, fallback_root):
            if root is None:
                continue
            store_dir = Path(root).expanduser() / store_id
            if not store_dir.is_dir():
                continue
            if any(
                match is not None and match.group("date") == today
                for path in store_dir.glob(f"{store_id}_nnos_*.sqlite3.gz")
                if (match := _BACKUP_NAME.fullmatch(path.name)) is not None
            ):
                return None
        return cls.create_backup(
            db_path,
            store_id=store_id,
            target_root=target_root,
            fallback_root=fallback_root,
            retention_count=retention_count,
        )

    @staticmethod
    def _destination_root(
        target_root: Path | None, fallback_root: Path, store_id: str
    ) -> tuple[Path, bool]:
        if target_root is not None:
            candidate = Path(target_root).expanduser()
            try:
                candidate.mkdir(parents=True, exist_ok=True)
                destination = candidate / store_id
                destination.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryFile(dir=destination):
                    pass
                return destination, False
            except OSError:
                pass
        destination = fallback_root / store_id
        destination.mkdir(parents=True, exist_ok=True)
        return destination, True

    @staticmethod
    def _prune(directory: Path, store_id: str, retention_count: int) -> int:
        def backup_order(path: Path) -> tuple[str, str]:
            match = _BACKUP_NAME.fullmatch(path.name)
            if match is None:
                return "", ""
            return match.group("date"), match.group("time")

        backups = sorted(
            (
                path
                for path in directory.glob(f"{store_id}_nnos_*.sqlite3.gz")
                if _BACKUP_NAME.fullmatch(path.name) is not None
            ),
            key=backup_order,
            reverse=True,
        )
        pruned = 0
        for old_backup in backups[retention_count:]:
            try:
                old_backup.unlink()
            except OSError:
                continue
            pruned += 1
        return pruned


__all__ = ["LedgerBackupResult", "LedgerBackupService"]
