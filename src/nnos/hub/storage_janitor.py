"""24/7 Server PC Storage Janitor — bounded LRU/age cleanup for Hub caches & backups (PR-197).

Safely enforces disk-size and retention ceilings on ephemeral server directories
(``hub_fetched`` media cache, ``ai_sha256_cache``, rotated ``logs``, and excess
local ``backups`` snapshots) while strictly protecting live SQLite databases,
active ``hub.log``, and ``media_vault`` originals.
"""

from __future__ import annotations

import logging
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PROTECTED_SUFFIXES = frozenset({".sqlite", ".sqlite-wal", ".sqlite-shm", ".db", ".db-wal"})
_PROTECTED_NAMES = frozenset({"hub.log", "hub.pid", "tokens.json", "store_profiles.json"})


@dataclass(frozen=True)
class StorageJanitorPolicy:
    hub_fetched_max_mb: float = 2048.0
    hub_fetched_max_age_days: float = 30.0
    ai_cache_max_mb: float = 256.0
    ai_cache_max_age_days: float = 30.0
    logs_max_mb: float = 200.0
    logs_max_age_days: float = 14.0
    keep_backup_snapshots: int = 14


class HubStorageJanitor:
    """Inspects and prunes bounded server cache/log/backup directories."""

    def __init__(
        self,
        data_root: Path,
        *,
        store_roots: list[Path] | None = None,
        policy: StorageJanitorPolicy | None = None,
    ) -> None:
        self.data_root = Path(data_root)
        self.store_roots = [Path(p) for p in (store_roots or ())]
        self.policy = policy or StorageJanitorPolicy()

    def _collect_bucket_dirs(self) -> dict[str, list[Path]]:
        roots = [self.data_root, *self.store_roots]
        seen: set[Path] = set()
        unique_roots: list[Path] = []
        for r in roots:
            resolved = r.resolve(strict=False)
            if resolved not in seen:
                seen.add(resolved)
                unique_roots.append(r)

        buckets: dict[str, list[Path]] = {
            "hub_fetched": [],
            "ai_sha256_cache": [],
            "logs": [],
            "backups": [],
        }
        for root in unique_roots:
            for rel in ("hub_fetched", "media_cache/hub_fetched", "media_vault/hub_fetched", ".thumb_cache"):
                p = root / rel
                if p.is_dir():
                    buckets["hub_fetched"].append(p)
            p_ai = root / "ai_sha256_cache"
            if p_ai.is_dir():
                buckets["ai_sha256_cache"].append(p_ai)
            for rel in ("logs", "v3_state"):
                p_logs = root / rel
                if p_logs.is_dir():
                    buckets["logs"].append(p_logs)
            for rel in ("backups", "backups_v3"):
                p_bak = root / rel
                if p_bak.is_dir():
                    buckets["backups"].append(p_bak)
        return buckets

    @staticmethod
    def _is_protected(path: Path) -> bool:
        name = path.name.lower()
        if name in _PROTECTED_NAMES:
            return True
        for suffix in _PROTECTED_SUFFIXES:
            if name.endswith(suffix):
                return True
        return False

    @staticmethod
    def _scan_files(dirs: list[Path]) -> list[tuple[Path, int, float]]:
        items: list[tuple[Path, int, float]] = []
        for d in dirs:
            if not d.is_dir():
                continue
            try:
                for p in d.rglob("*"):
                    if not p.is_file():
                        continue
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    items.append((p, int(st.st_size), float(st.st_mtime)))
            except OSError:
                continue
        return items

    def _disk_stats(self) -> dict[str, float]:
        target = self.data_root if self.data_root.exists() else Path.cwd()
        try:
            usage = shutil.disk_usage(target)
            return {
                "disk_total_gb": round(usage.total / (1024**3), 2),
                "disk_used_gb": round(usage.used / (1024**3), 2),
                "disk_free_gb": round(usage.free / (1024**3), 2),
                "disk_used_pct": round((usage.used / max(1, usage.total)) * 100.0, 1),
            }
        except OSError:
            return {
                "disk_total_gb": 0.0,
                "disk_used_gb": 0.0,
                "disk_free_gb": 0.0,
                "disk_used_pct": 0.0,
            }

    def inspect(self) -> dict[str, Any]:
        buckets = self._collect_bucket_dirs()
        summary: dict[str, dict[str, Any]] = {}
        total_bytes = 0
        for name, dirs in buckets.items():
            files = self._scan_files(dirs)
            size_bytes = sum(sz for _, sz, _ in files)
            total_bytes += size_bytes
            summary[name] = {
                "file_count": len(files),
                "size_mb": round(size_bytes / (1024 * 1024), 2),
                "dir_count": len(dirs),
            }
        return {
            "data_root": str(self.data_root),
            "managed_total_mb": round(total_bytes / (1024 * 1024), 2),
            "buckets": summary,
            "policy": {
                "hub_fetched_max_mb": self.policy.hub_fetched_max_mb,
                "ai_cache_max_mb": self.policy.ai_cache_max_mb,
                "logs_max_mb": self.policy.logs_max_mb,
                "keep_backup_snapshots": self.policy.keep_backup_snapshots,
            },
            **self._disk_stats(),
        }

    def cleanup(self, *, dry_run: bool = False) -> dict[str, Any]:
        now = time.time()
        buckets = self._collect_bucket_dirs()
        removed_files = 0
        freed_bytes = 0
        per_bucket: dict[str, dict[str, Any]] = {}

        bucket_limits: dict[str, tuple[float, float]] = {
            "hub_fetched": (
                self.policy.hub_fetched_max_mb * 1024 * 1024,
                self.policy.hub_fetched_max_age_days * 86400.0,
            ),
            "ai_sha256_cache": (
                self.policy.ai_cache_max_mb * 1024 * 1024,
                self.policy.ai_cache_max_age_days * 86400.0,
            ),
            "logs": (
                self.policy.logs_max_mb * 1024 * 1024,
                self.policy.logs_max_age_days * 86400.0,
            ),
        }

        for name, (max_bytes, max_age_sec) in bucket_limits.items():
            files = self._scan_files(buckets[name])
            # Sort oldest first (LRU by mtime)
            files.sort(key=lambda item: item[2])
            b_removed = 0
            b_freed = 0
            remaining: list[tuple[Path, int, float]] = []

            # Pass 1: age eviction
            for path, size, mtime in files:
                if self._is_protected(path):
                    remaining.append((path, size, mtime))
                    continue
                if (now - mtime) > max_age_sec:
                    if self._unlink_safe(path, dry_run=dry_run):
                        b_removed += 1
                        b_freed += size
                    else:
                        remaining.append((path, size, mtime))
                else:
                    remaining.append((path, size, mtime))

            # Pass 2: size ceiling LRU eviction
            total_sz = sum(sz for _, sz, _ in remaining)
            if total_sz > max_bytes:
                for path, size, _mtime in remaining:
                    if total_sz <= max_bytes:
                        break
                    if self._is_protected(path):
                        continue
                    if self._unlink_safe(path, dry_run=dry_run):
                        b_removed += 1
                        b_freed += size
                        total_sz -= size

            removed_files += b_removed
            freed_bytes += b_freed
            per_bucket[name] = {
                "removed_files": b_removed,
                "freed_mb": round(b_freed / (1024 * 1024), 2),
            }

        # Pass 3: backups retention (keep latest N snapshots per backup directory)
        bak_removed = 0
        bak_freed = 0
        keep_n = max(3, int(self.policy.keep_backup_snapshots))
        for bdir in buckets["backups"]:
            try:
                entries = sorted(
                    (p for p in bdir.iterdir() if p.is_file() or p.is_dir()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
            except OSError:
                continue
            for stale in entries[keep_n:]:
                if stale.is_file():
                    sz = stale.stat().st_size if stale.exists() else 0
                    if self._unlink_safe(stale, dry_run=dry_run):
                        bak_removed += 1
                        bak_freed += sz
                elif stale.is_dir():
                    sz = sum(
                        f.stat().st_size for f in stale.rglob("*") if f.is_file()
                    )
                    if not dry_run:
                        try:
                            shutil.rmtree(stale, ignore_errors=True)
                            bak_removed += 1
                            bak_freed += sz
                        except OSError:
                            pass
                    else:
                        bak_removed += 1
                        bak_freed += sz
        removed_files += bak_removed
        freed_bytes += bak_freed
        per_bucket["backups"] = {
            "removed_files": bak_removed,
            "freed_mb": round(bak_freed / (1024 * 1024), 2),
        }

        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "removed_files": removed_files,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
            "buckets": per_bucket,
            **self._disk_stats(),
        }

    @staticmethod
    def _unlink_safe(path: Path, *, dry_run: bool) -> bool:
        if dry_run:
            return True
        try:
            os.unlink(path)
            return True
        except OSError as exc:
            logger.debug("StorageJanitor skip %s: %s", path, exc)
            return False


__all__ = [
    "HubStorageJanitor",
    "StorageJanitorPolicy",
]
