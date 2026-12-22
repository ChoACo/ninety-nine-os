"""24/7 background maintenance scheduler (daily backups, GDrive mirror, retention, pruning)."""

from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from nnos.v3_server.config import ServerSettings
from nnos.v3_server.db import DatabaseRegistry
from nnos.v3_server.job_queue import is_damine_lockout_window
from nnos.v3_server.maintenance import archive_cold_media_for_store, backup_and_verify_store
from nnos.v3_server.notifications import NotificationStore
from nnos.v3_server.security import AuthRateLimiter

logger = logging.getLogger(__name__)
KST = timezone(timedelta(hours=9))


def prune_old_backups(backup_dir: Path, *, retention_days: int) -> int:
    """Remove backup .sqlite3 files older than retention_days."""
    if not backup_dir.is_dir():
        return 0
    cutoff = time.time() - (max(1, retention_days) * 86400)
    removed = 0
    for f in backup_dir.glob("*.sqlite3"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except OSError:
            continue
    return removed


class MaintenanceScheduler:
    """Lightweight daemon thread running periodic hygiene & daily verified backups."""

    def __init__(
        self,
        settings: ServerSettings,
        db_registry: DatabaseRegistry,
        rate_limiter: AuthRateLimiter,
        notifications: NotificationStore,
        *,
        tick_sec: float = 30.0,
    ) -> None:
        self._settings = settings
        self._db_registry = db_registry
        self._rate_limiter = rate_limiter
        self._notifications = notifications
        self._tick_sec = max(1.0, tick_sec)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_backup_date: str | None = None
        self._last_backup_attempt_mono: float = 0.0
        self._last_backup_summary: dict[str, Any] | None = None
        self._last_archive_summary: dict[str, Any] | None = None
        self._last_briefing_slots: dict[str, str] = {}
        self._state_path = self._settings.state_dir / "scheduler_state.json"
        self._load_state()

    def _load_state(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._last_backup_date = raw.get("last_backup_date")
                if isinstance(raw.get("last_backup_summary"), dict):
                    self._last_backup_summary = raw["last_backup_summary"]
                if isinstance(raw.get("last_archive_summary"), dict):
                    self._last_archive_summary = raw["last_archive_summary"]
                if isinstance(raw.get("last_briefing_slots"), dict):
                    self._last_briefing_slots = {
                        str(k): str(v) for k, v in raw["last_briefing_slots"].items()
                    }
        except Exception as exc:
            logger.debug("Failed loading scheduler state: %s", exc)

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "last_backup_date": self._last_backup_date,
                "last_backup_summary": self._last_backup_summary,
                "last_archive_summary": self._last_archive_summary,
                "last_briefing_slots": self._last_briefing_slots,
            }
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._state_path)
        except Exception as exc:
            logger.debug("Failed saving scheduler state: %s", exc)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="nnos-v3-maintenance", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def run_all_backups_now(self) -> dict[str, Any]:
        """Run online backup + FK verification + optional GDrive mirror for both stores."""
        results: dict[str, Any] = {}
        all_ok = True
        for store_id, cfg in self._settings.stores.items():
            store_db = self._db_registry.get(store_id)
            if not store_db.exists():
                results[store_id] = {"ok": False, "error": "db_missing"}
                all_ok = False
                continue
            try:
                res = backup_and_verify_store(store_db)
                mirrored_path: str | None = None
                if self._settings.backup_mirror_dir is not None:
                    mirror_target = self._settings.backup_mirror_dir / store_id
                    mirror_target.mkdir(parents=True, exist_ok=True)
                    src_file = Path(res["backup_path"])
                    dst_file = mirror_target / src_file.name
                    shutil.copy2(src_file, dst_file)
                    mirrored_path = str(dst_file)
                    prune_old_backups(
                        mirror_target, retention_days=self._settings.backup_retention_days
                    )
                prune_old_backups(
                    cfg.data_dir / "backups_v3",
                    retention_days=self._settings.backup_retention_days,
                )
                res["mirrored_path"] = mirrored_path
                try:
                    res["wal_checkpoint"] = store_db.checkpoint_and_optimize()
                except Exception as ck_exc:
                    logger.debug("WAL checkpoint skipped for %s: %s", store_id, ck_exc)
                results[store_id] = res
                if not res.get("ok"):
                    all_ok = False
            except Exception as exc:
                logger.exception("Backup failed for %s: %s", store_id, exc)
                results[store_id] = {"ok": False, "error": str(exc)}
                all_ok = False

        summary = {
            "ok": all_ok,
            "ran_at": datetime.now(KST).isoformat(timespec="seconds"),
            "stores": results,
        }
        self._last_backup_summary = summary
        if all_ok:
            self._last_backup_date = datetime.now(KST).strftime("%Y-%m-%d")
        self._save_state()
        self._notifications.record(
            level="info" if all_ok else "error",
            category="backup",
            title="일일 DB 백업 완료" if all_ok else "일일 DB 백업 오류",
            message=f"전체 성공={all_ok} ({', '.join(results.keys())})",
        )
        return summary

    def run_cold_archive_now(self, *, batch_limit: int = 50) -> dict[str, Any]:
        """Archive 30+ day terminal SKU original photos to Google Drive / cold archive dir."""
        archive_root = self._settings.archive_mirror_dir
        if archive_root is None:
            return {
                "ok": True,
                "skipped": "archive_dir_not_configured",
                "ran_at": datetime.now(KST).isoformat(timespec="seconds"),
                "stores": {},
            }
        results: dict[str, Any] = {}
        all_ok = True
        total_archived = 0
        for store_id in self._settings.stores:
            store_db = self._db_registry.get(store_id)
            if not store_db.exists():
                results[store_id] = {"ok": False, "error": "db_missing"}
                all_ok = False
                continue
            try:
                res = archive_cold_media_for_store(
                    store_db,
                    archive_root,
                    archive_after_days=self._settings.cold_archive_after_days,
                    batch_limit=batch_limit,
                )
                results[store_id] = res
                total_archived += int(res.get("archived_count") or 0)
                if not res.get("ok"):
                    all_ok = False
            except Exception as exc:
                logger.exception("Cold archive failed for %s: %s", store_id, exc)
                results[store_id] = {"ok": False, "error": str(exc)}
                all_ok = False

        summary = {
            "ok": all_ok,
            "ran_at": datetime.now(KST).isoformat(timespec="seconds"),
            "archived_total": total_archived,
            "stores": results,
        }
        self._last_archive_summary = summary
        self._save_state()
        self._notifications.record(
            level="info" if all_ok else "error",
            category="archive",
            title="콜드 아카이빙 완료" if all_ok else "콜드 아카이빙 오류",
            message=f"이관={total_archived}건, 성공={all_ok}",
        )
        return summary

    def status(self) -> dict[str, Any]:
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "last_backup_date": self._last_backup_date,
            "last_backup_summary": self._last_backup_summary,
            "last_archive_summary": self._last_archive_summary,
            "mirror_dir": (
                str(self._settings.backup_mirror_dir) if self._settings.backup_mirror_dir else None
            ),
            "archive_dir": (
                str(self._settings.archive_mirror_dir)
                if self._settings.archive_mirror_dir
                else None
            ),
            "cold_archive_after_days": self._settings.cold_archive_after_days,
            "retention_days": self._settings.backup_retention_days,
        }

    def _maybe_dispatch_scheduled_briefing(self, now: datetime) -> None:
        """Dispatch 08:30 morning / 21:30 closing / Sunday 22:00 weekly_picking briefings."""
        from nnos.services.cfo_service import compute_store_pnl
        from nnos.services.executive_briefing import build_executive_briefing, should_deliver_push

        if not should_deliver_push(severity="INFO", now=now):
            return

        slot: str | None = None
        slot_key = now.strftime("%Y-%m-%d")
        if now.hour == 8 and 30 <= now.minute < 40:
            slot = "morning"
        elif now.hour == 21 and 30 <= now.minute < 40:
            slot = "closing"
        elif now.weekday() == 6 and now.hour == 22 and 0 <= now.minute < 15:
            slot = "weekly_picking"
            iso = now.isocalendar()
            slot_key = f"{iso.year}-W{iso.week:02d}"

        if slot is None or self._last_briefing_slots.get(slot) == slot_key:
            return

        period = now.strftime("%Y-%m")
        store_id = "ninety_nine" if "ninety_nine" in self._settings.stores else next(
            iter(self._settings.stores), ""
        )
        if not store_id:
            return
        store_db = self._db_registry.get(store_id)
        if not store_db.exists():
            return
        with store_db.read_conn() as conn:
            pnl = compute_store_pnl(conn, store_id=store_id, period_month=period)
        brief = build_executive_briefing(
            slot=slot,
            pnl=pnl,
            bunjang_up_credits={},
            now=now,
        )
        self._notifications.record(
            level="info",
            category=f"briefing_{slot}",
            title=str(brief["headline"]),
            message=(
                f"매출 {pnl.gross_revenue_krw:,}원 · 공헌이익 {pnl.contribution_margin_krw:,}원 · "
                f"30일+체류 {pnl.stale_30d_ratio_pct:.1f}%"
            ),
        )
        self._last_briefing_slots[slot] = slot_key
        self._save_state()

    def _loop(self) -> None:
        while not self._stop_event.wait(self._tick_sec):
            try:
                self._rate_limiter.prune()
                now = datetime.now(KST)
                today = now.strftime("%Y-%m-%d")
                if not self._settings.dry_run and not is_damine_lockout_window(now):
                    self._maybe_dispatch_scheduled_briefing(now)
                backup_due = (
                    (now.hour in {4, 10, 16, 22} and now.minute < 10)
                    and (
                        self._last_backup_attempt_mono == 0.0
                        or (time.monotonic() - self._last_backup_attempt_mono) >= 18_000.0
                    )
                )
                if (
                    not self._settings.dry_run
                    and backup_due
                    and not is_damine_lockout_window(now)
                ):
                    self._last_backup_attempt_mono = time.monotonic()
                    backup_res = self.run_all_backups_now()
                    if backup_res.get("ok"):
                        if now.hour == 4 and self._settings.archive_mirror_dir is not None:
                            self.run_cold_archive_now()
                        self._last_backup_date = today
                        self._save_state()
            except Exception as exc:
                logger.exception("Maintenance scheduler tick error: %s", exc)
