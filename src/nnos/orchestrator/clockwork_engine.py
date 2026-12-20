"""PR-70: Autonomous Clockwork Orchestrator for self-maintaining channel sync."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from nnos.domain.entities import kst_now
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.orchestrator.session_coordinator import ChannelSessionCoordinator

logger = logging.getLogger(__name__)


def _drift_signature(diag: Any) -> tuple[int, ...]:
    """Compact drift signature used to prevent identical-state Fast-Track loops."""
    return (
        int(getattr(diag, "total_drift", 0) or 0),
        int(getattr(diag, "unhidden_cross_channel_sold", 0) or 0),
        int(getattr(diag, "bunjang_duplicate_listings", 0) or 0),
        int(getattr(diag, "sku_state_mismatches", 0) or 0),
        int(getattr(diag, "band_duplicate_active_posts", 0) or 0),
        int(getattr(diag, "bunjang_dirty_count", 0) or 0),
        int(getattr(diag, "band_stale_reserved_rows", 0) or 0),
    )


@dataclass(frozen=True, slots=True)
class ClockworkGear:
    """Declarative schedule definition for one autonomous background gear."""

    gear_id: str
    label: str
    interval_sec: int
    priority: int
    uses_band_cdp: bool = False
    channel_scope: str = "bunjang"
    error_backoff_sec: int = 300


@dataclass(frozen=True, slots=True)
class ClockworkRunResult:
    """Structured outcome of a single gear execution."""

    gear_id: str
    label: str
    status: str  # "OK" | "NOOP" | "SKIPPED_LOCKOUT" | "ERROR"
    summary: str
    mutated: bool = False
    finished_at: str = ""


DEFAULT_CLOCKWORK_GEARS: tuple[ClockworkGear, ...] = (
    ClockworkGear(
        gear_id="band_sold_bunjang_hide",
        label="밴드 판매 → 번장 자동 숨김",
        interval_sec=120,
        priority=1,
        uses_band_cdp=False,
    ),
    ClockworkGear(
        gear_id="bunjang_dirty_push",
        label="번장 수정 미반영 자동 푸시",
        interval_sec=180,
        priority=2,
        uses_band_cdp=False,
    ),
    ClockworkGear(
        gear_id="ssot_drift_self_heal",
        label="원장 가계도 자가치유 · 30일 폐기",
        interval_sec=1800,
        priority=3,
        uses_band_cdp=False,
        channel_scope="ledger",
    ),
    ClockworkGear(
        gear_id="band_incremental_sync",
        label="밴드 최근 3일 증분 동기화",
        interval_sec=600,
        priority=4,
        uses_band_cdp=True,
        channel_scope="band",
    ),
    ClockworkGear(
        gear_id="bunjang_sold_sync",
        label="번장 실시간 · 판매완료 통합 동기화",
        interval_sec=900,
        priority=5,
        uses_band_cdp=False,
        channel_scope="both",
    ),
    ClockworkGear(
        gear_id="band_reservation_live_sync",
        label="밴드 예약글 실시간 상태 대조",
        interval_sec=600,
        priority=6,
        uses_band_cdp=True,
        channel_scope="band",
    ),
    ClockworkGear(
        gear_id="band_30d_full_reconcile",
        label="밴드 30일 삭제·원장 일일 대조",
        interval_sec=86400,
        priority=7,
        uses_band_cdp=True,
        channel_scope="band",
        error_backoff_sec=1800,
    ),
    ClockworkGear(
        gear_id="band_7d_grace_cleanup",
        label="밴드 판매 7일 경과 번장 자동 삭제",
        interval_sec=3600,
        priority=8,
        uses_band_cdp=False,
    ),
    ClockworkGear(
        gear_id="ai_optimization_diagnose",
        label="학습 AI 매물 진단 · 추천가 갱신",
        interval_sec=3600,
        priority=9,
        uses_band_cdp=False,
        channel_scope="ledger",
    ),
)


def is_in_damine_band_lockout(
    store_profile_id: str,
    now_kst: datetime | None = None,
) -> bool:
    """Return True during Damine 21:00/22:00 lockout across ALL stores (_GLOBAL_CHROME_LOCK)."""
    from nnos.domain.damine_lockout import is_damine_lockout_window_kst

    del store_profile_id  # Lockout applies globally across all stores sharing Chrome.
    return is_damine_lockout_window_kst(now_kst)


class AutonomousClockworkEngine:
    """Serial priority scheduler running independent sync gears like clockwork."""

    def __init__(
        self,
        db: LedgerDatabase,
        runtime: Any,
        *,
        store_profile_id: str = "ninety_nine",
        gears: tuple[ClockworkGear, ...] = DEFAULT_CLOCKWORK_GEARS,
        startup_grace_sec: int = 90,
        now_provider: Callable[[], datetime] = kst_now,
        session_coordinator: ChannelSessionCoordinator | None = None,
    ) -> None:
        self._db = db
        self._runtime = runtime
        self.session_coordinator = session_coordinator or ChannelSessionCoordinator()
        self.store_profile_id = str(store_profile_id or "ninety_nine")
        self._gears = tuple(sorted(gears, key=lambda g: g.priority))
        self._now_provider = now_provider
        self._started_at = self._now_provider()
        self._startup_grace_sec = max(0, int(startup_grace_sec))
        self._next_due: dict[str, datetime] = {
            gear.gear_id: self._started_at + timedelta(seconds=self._startup_grace_sec)
            for gear in self._gears
        }
        self.last_result: ClockworkRunResult | None = None
        self._activity_log: deque[ClockworkRunResult] = deque(maxlen=25)
        self._paused: bool = False
        self._last_run_at: dict[str, datetime] = {}
        self._last_error_until: dict[str, datetime] = {}
        self._fast_track_suppressed_sig: dict[str, tuple[int, ...]] = {}
        self._last_self_heal_at: str = ""

    def _record_result(self, result: ClockworkRunResult) -> None:
        self.last_result = result
        if result.status != "NOOP" or result.mutated:
            self._activity_log.appendleft(result)

    @property
    def is_paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        """Pause autonomous background gear selection (manual/lockout checks remain intact)."""
        self._paused = True

    def resume(self) -> None:
        """Resume autonomous background gear selection."""
        self._paused = False

    def recent_activity(self, limit: int = 10) -> list[dict[str, object]]:
        """Return newest-first autonomous execution history entries."""
        items = list(self._activity_log)[: max(1, int(limit))]
        return [
            {
                "gear_id": item.gear_id,
                "label": item.label,
                "status": item.status,
                "summary": item.summary,
                "mutated": item.mutated,
                "finished_at": item.finished_at,
            }
            for item in items
        ]

    def count_double_sale_warnings(self) -> int:
        """Count SOLD SKUs currently flagged with a Band/Bunjang double-sale warning."""
        try:
            with self._db.read_connection() as conn:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM skus
                    WHERE state IN ('SOLD', 'LIQUIDATED')
                      AND json_extract(attributes_json, '$.double_sale_warning') = 1;
                    """
                ).fetchone()
            return int(row["cnt"] or 0) if row is not None else 0
        except Exception:
            return 0

    def telemetry_status(
        self,
        now: datetime | None = None,
        *,
        active_gear_label: str = "",
    ) -> dict[str, object]:
        """Return live gauge-bar telemetry for Dashboard v3 without side effects."""
        current = now or self._now_provider()
        last_summary = self.last_result.summary if self.last_result is not None else ""
        last_finished = self.last_result.finished_at if self.last_result is not None else ""
        if active_gear_label:
            return {
                "state": "RUNNING",
                "active_label": active_gear_label,
                "next_gear_label": active_gear_label,
                "seconds_until_next": 0,
                "progress_pct": -1,
                "last_summary": last_summary,
                "last_finished_at": last_finished,
                "gear_count": len(self._gears),
                "recent_activity": self.recent_activity(limit=8),
                "double_sale_warning_count": self.count_double_sale_warnings(),
            }

        elapsed_since_start = max(0.0, (current - self._started_at).total_seconds())
        if self._startup_grace_sec > 0 and elapsed_since_start < self._startup_grace_sec:
            remaining = int(max(0.0, self._startup_grace_sec - elapsed_since_start))
            pct = int(min(99, max(5, round(elapsed_since_start * 100.0 / self._startup_grace_sec))))
            return {
                "state": "WARMUP",
                "active_label": f"엔진 초기 안정화 ({remaining}초 후 자율 가동)",
                "next_gear_label": self._gears[0].label if self._gears else "",
                "seconds_until_next": remaining,
                "progress_pct": pct,
                "last_summary": last_summary,
                "last_finished_at": last_finished,
                "gear_count": len(self._gears),
                "recent_activity": self.recent_activity(limit=8),
                "double_sale_warning_count": self.count_double_sale_warnings(),
            }

        band_locked = is_in_damine_band_lockout(self.store_profile_id, current)
        if self._paused and not band_locked:
            return {
                "state": "PAUSED",
                "paused": True,
                "active_label": "일시정지됨 (원격 제어)",
                "next_gear_label": "",
                "seconds_until_next": 0,
                "progress_pct": 0,
                "last_summary": last_summary,
                "last_finished_at": last_finished,
                "gear_count": len(self._gears),
                "recent_activity": self.recent_activity(limit=8),
                "double_sale_warning_count": self.count_double_sale_warnings(),
            }
        soonest_gear: ClockworkGear | None = None
        soonest_sec: float | None = None
        for gear in self._gears:
            if gear.uses_band_cdp and band_locked:
                continue
            due_at = self._next_due.get(gear.gear_id, current)
            rem = max(0.0, (due_at - current).total_seconds())
            if soonest_sec is None or rem < soonest_sec:
                soonest_sec = rem
                soonest_gear = gear

        if soonest_gear is None:
            return {
                "state": "LOCKOUT" if band_locked else "IDLE",
                "active_label": "다미네 21:00 마감 락아웃 보호" if band_locked else "자율 대기 중",
                "next_gear_label": "",
                "seconds_until_next": 0,
                "progress_pct": 100,
                "last_summary": last_summary,
                "last_finished_at": last_finished,
                "gear_count": len(self._gears),
                "recent_activity": self.recent_activity(limit=8),
                "double_sale_warning_count": self.count_double_sale_warnings(),
            }

        rem_int = int(soonest_sec or 0)
        interval = max(1, soonest_gear.interval_sec)
        pct = int(min(100, max(5, round((1.0 - min(rem_int, interval) / interval) * 100.0))))
        return {
            "state": "LOCKOUT" if band_locked else "IDLE",
            "active_label": soonest_gear.label,
            "next_gear_label": soonest_gear.label,
            "seconds_until_next": rem_int,
            "progress_pct": pct,
            "last_summary": last_summary,
            "last_finished_at": last_finished,
            "gear_count": len(self._gears),
            "recent_activity": self.recent_activity(limit=8),
            "double_sale_warning_count": self.count_double_sale_warnings(),
        }

    def autonomous_os_health(self, now: datetime | None = None) -> dict[str, Any]:
        """Return real-time Autonomous OS drift diagnosis and health score."""
        from nnos.orchestrator.autonomous_os import diagnose_store_drift

        try:
            diag = diagnose_store_drift(self._db, now=now or self._now_provider()).as_dict()
        except Exception as exc:
            diag = {
                "health_score": 100,
                "total_drift": 0,
                "policy_reason": f"진단 대기 ({type(exc).__name__})",
            }
        diag["last_self_heal_at"] = self._last_self_heal_at
        diag["gear_count"] = len(self._gears)
        return diag

    def pick_next_due_gear(self, now: datetime | None = None) -> ClockworkGear | None:
        """Pick the highest-priority due gear using AI drift policy + Damine Band lockout."""
        if self._paused:
            return None
        current = now or self._now_provider()
        if (current - self._started_at).total_seconds() < self._startup_grace_sec:
            return None
        band_locked = is_in_damine_band_lockout(self.store_profile_id, current)
        band_delegated = bool(getattr(self._runtime, "_remote_cdp_delegated", False))

        # AI Drift Fast-Track: pull urgent self-heal / hide / dirty-push / sync forward
        # without waiting for fixed timers (respecting 90s cooldown & no-op suppression).
        try:
            from nnos.orchestrator.autonomous_os import diagnose_store_drift

            diag = diagnose_store_drift(self._db, now=current)
            rec_id = diag.recommended_gear_id
            if rec_id:
                rec_gear = next((g for g in self._gears if g.gear_id == rec_id), None)
                if rec_gear is not None and not (
                    rec_gear.uses_band_cdp and (band_locked or band_delegated)
                ):
                    cur_sig = _drift_signature(diag)
                    suppressed_sig = self._fast_track_suppressed_sig.get(rec_id)
                    if suppressed_sig is not None and suppressed_sig == cur_sig:
                        rec_gear = None
                    elif suppressed_sig is not None:
                        self._fast_track_suppressed_sig.pop(rec_id, None)
                    if rec_gear is not None:
                        err_until = self._last_error_until.get(rec_id)
                        last_ran = self._last_run_at.get(rec_id)
                        in_backoff = err_until is not None and current < err_until
                        in_cooldown = (
                            last_ran is not None and (current - last_ran).total_seconds() < 90
                        )
                        if not in_backoff and not in_cooldown:
                            return rec_gear
        except Exception:
            pass

        for gear in self._gears:
            if gear.uses_band_cdp and (band_locked or band_delegated):
                continue
            due_at = self._next_due.get(gear.gear_id, current)
            if current >= due_at:
                self._fast_track_suppressed_sig.pop(gear.gear_id, None)
                return gear
        return None

    def run_gear(
        self,
        gear: ClockworkGear,
        *,
        now: datetime | None = None,
    ) -> ClockworkRunResult:
        """Execute a single gear safely, updating its next due time with backoff on error."""
        current = now or self._now_provider()
        if gear.uses_band_cdp and bool(
            getattr(self._runtime, "_remote_cdp_delegated", False)
        ):
            result = ClockworkRunResult(
                gear_id=gear.gear_id,
                label=gear.label,
                status="SKIPPED_DELEGATED",
                summary="24시간 서버 PC 전담 처리 중",
                mutated=False,
                finished_at=current.isoformat(timespec="seconds"),
            )
            self._next_due[gear.gear_id] = current + timedelta(seconds=gear.interval_sec)
            return result
        if gear.uses_band_cdp and is_in_damine_band_lockout(
            self.store_profile_id, current
        ):
            result = ClockworkRunResult(
                gear_id=gear.gear_id,
                label=gear.label,
                status="SKIPPED_LOCKOUT",
                summary="다미네 21:00 마감 락아웃 보호로 대기",
                mutated=False,
                finished_at=current.isoformat(timespec="seconds"),
            )
            self._record_result(result)
            return result

        try:
            with self.session_coordinator.try_acquire_autonomous(
                gear.channel_scope
            ) as acquired:
                if not acquired:
                    result = ClockworkRunResult(
                        gear_id=gear.gear_id,
                        label=gear.label,
                        status="SKIPPED_BUSY",
                        summary="사용자 채널 작업 우선 양보",
                        mutated=False,
                        finished_at=current.isoformat(timespec="seconds"),
                    )
                    self.last_result = result
                    return result
                status, summary, mutated = self._dispatch_gear(gear.gear_id)
            finished_now = now if now is not None else self._now_provider()
            self._last_run_at[gear.gear_id] = finished_now
            if status == "ERROR":
                backoff_until = finished_now + timedelta(seconds=gear.error_backoff_sec)
                self._last_error_until[gear.gear_id] = backoff_until
                self._next_due[gear.gear_id] = backoff_until
            else:
                self._last_error_until.pop(gear.gear_id, None)
                self._next_due[gear.gear_id] = finished_now + timedelta(seconds=gear.interval_sec)
                try:
                    from nnos.orchestrator.autonomous_os import diagnose_store_drift

                    post_diag = diagnose_store_drift(self._db, now=finished_now)
                    if post_diag.recommended_gear_id == gear.gear_id and not mutated:
                        self._fast_track_suppressed_sig[gear.gear_id] = _drift_signature(post_diag)
                    elif post_diag.recommended_gear_id != gear.gear_id:
                        self._fast_track_suppressed_sig.pop(gear.gear_id, None)
                except Exception:
                    pass
            # If Band incremental sync promoted SOLD SKUs, trigger hide gear right away.
            if gear.gear_id == "band_incremental_sync" and mutated:
                self._next_due["band_sold_bunjang_hide"] = finished_now
            if status == "OK":
                logger.info(
                    "자율 톱니바퀴 [%s/%s] 완료: %s",
                    self.store_profile_id,
                    gear.gear_id,
                    summary,
                )
            result = ClockworkRunResult(
                gear_id=gear.gear_id,
                label=gear.label,
                status=status,
                summary=summary,
                mutated=mutated,
                finished_at=self._now_provider().isoformat(timespec="seconds"),
            )
        except Exception as exc:
            logger.warning(
                "자율 톱니바퀴 [%s/%s] 오류 (백오프 %ds): %s",
                self.store_profile_id,
                gear.gear_id,
                gear.error_backoff_sec,
                exc,
                exc_info=True,
            )
            backoff_until = current + timedelta(seconds=gear.error_backoff_sec)
            self._last_error_until[gear.gear_id] = backoff_until
            self._next_due[gear.gear_id] = backoff_until
            result = ClockworkRunResult(
                gear_id=gear.gear_id,
                label=gear.label,
                status="ERROR",
                summary=f"{gear.label} 보류: {type(exc).__name__}",
                mutated=False,
                finished_at=self._now_provider().isoformat(timespec="seconds"),
            )
        self._record_result(result)
        return result

    def _find_band_sold_unhidden_bunjang_skus(self) -> list[str]:
        sku_repo = SkuRepository(self._db)
        listing_repo = ListingRepository(self._db)
        pending: list[str] = []
        for sku in sku_repo.list_by_state(SkuState.SOLD):
            if sku.sold_channel in {None, ChannelCode.BUNJANG}:
                continue
            if bool(sku.attributes.get("bunjang_deleted_after_3d")):
                continue
            for listing in listing_repo.list_for_sku(sku.sku_id):
                payload = getattr(listing, "channel_payload", None) or {}
                is_hidden = bool(
                    payload.get("bunjang_hidden")
                    or payload.get("hidden")
                    or sku.attributes.get("bunjang_hidden")
                )
                if (
                    listing.channel_code == ChannelCode.BUNJANG
                    and listing.remote_listing_id
                    and listing.listing_status == ListingStatus.ACTIVE
                    and not is_hidden
                ):
                    pending.append(sku.sku_id)
                    break
        return pending

    def _find_dirty_bunjang_skus(self) -> list[str]:
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT l.sku_id
                FROM channel_listings AS l
                JOIN skus AS s ON s.sku_id = l.sku_id
                WHERE UPPER(l.channel_code) = 'BUNJANG'
                  AND COALESCE(l.remote_listing_id, '') != ''
                  AND l.listing_status = 'ACTIVE'
                  AND COALESCE(
                      json_array_length(json_extract(s.attributes_json, '$.bunjang_dirty_fields')),
                      0
                  ) > 0
                  AND s.state NOT IN ('SOLD', 'LIQUIDATED');
                """
            ).fetchall()
        return [str(row["sku_id"]) for row in rows if str(row["sku_id"] or "").strip()]

    def _dispatch_gear(self, gear_id: str) -> tuple[str, str, bool]:
        if self._runtime is None:
            return "NOOP", "런타임 미연결", False

        if gear_id == "band_sold_bunjang_hide":
            sku_ids = self._find_band_sold_unhidden_bunjang_skus()
            if not sku_ids:
                return "NOOP", "숨김 대기 없음", False
            hide_fn = getattr(self._runtime, "hide_bunjang_skus", None)
            if not callable(hide_fn):
                return "NOOP", "번장 숨김 서비스 미연결", False
            res = hide_fn(sku_ids)
            if isinstance(res, dict) and any(
                k in res for k in ("hidden_count", "changed_count", "failed_count")
            ):
                hidden_cnt = int(res.get("hidden_count", res.get("changed_count", 0)) or 0)
                failed_cnt = int(res.get("failed_count", 0) or 0)
                if hidden_cnt == 0 and failed_cnt > 0:
                    return "ERROR", f"타채널 판매분 번장 자동 숨김 실패 {failed_cnt}건", False
                if hidden_cnt == 0:
                    return "NOOP", "번장 숨김 대상 이미 처리됨", False
                note = f" (실패 {failed_cnt}건)" if failed_cnt > 0 else ""
                return "OK", f"타채널 판매분 번장 자동 숨김 {hidden_cnt}건{note}", True
            return "OK", f"타채널 판매분 번장 자동 숨김 {len(sku_ids)}건", True

        if gear_id == "bunjang_dirty_push":
            dirty_ids = self._find_dirty_bunjang_skus()
            if not dirty_ids:
                return "NOOP", "수정 미반영 없음", False
            push_fn = getattr(self._runtime, "push_bunjang_updates", None)
            if not callable(push_fn):
                return "NOOP", "번장 수정 푸시 서비스 미연결", False
            res = push_fn(dirty_ids)
            if isinstance(res, dict) and any(
                k in res for k in ("applied_count", "failed_count", "skipped_count")
            ):
                applied_cnt = int(res.get("applied_count", 0) or 0)
                failed_cnt = int(res.get("failed_count", 0) or 0)
                if applied_cnt == 0 and failed_cnt > 0:
                    return "ERROR", f"번장 수정 미반영 푸시 실패 {failed_cnt}건", False
                if applied_cnt == 0:
                    return "NOOP", "번장 수정 미반영 대상 건너뜀", False
                note = f" (실패 {failed_cnt}건)" if failed_cnt > 0 else ""
                return "OK", f"번장 수정 미반영 자동 반영 {applied_cnt}건{note}", True
            return "OK", f"번장 수정 미반영 자동 반영 {len(dirty_ids)}건", True

        if gear_id == "ssot_drift_self_heal":
            from nnos.orchestrator.autonomous_os import run_ssot_self_heal

            res = run_ssot_self_heal(self._db, retention_days=30, now=self._now_provider())
            self._last_self_heal_at = str(res.get("healed_at") or "")
            changed = int(res.get("total_changed", 0) or 0)
            if changed == 0:
                return "NOOP", "원장 가계도 드리프트 0건 (정상)", False
            parts = []
            if res.get("bunjang_dup_removed"):
                parts.append(f"번장중복 {res['bunjang_dup_removed']}")
            if res.get("sku_state_healed"):
                parts.append(f"상태교정 {res['sku_state_healed']}")
            if res.get("band_dup_superseded"):
                parts.append(f"밴드중복 {res['band_dup_superseded']}")
            purged = (
                int(res.get("bunjang_30d_purged", 0))
                + int(res.get("band_30d_purged_posts", 0))
                + int(res.get("band_30d_purged_listings", 0))
            )
            if purged:
                parts.append(f"30일폐기 {purged}")
            detail = " · ".join(parts) if parts else f"정리 {changed}건"
            return "OK", f"원장 자가치유 완료 ({detail})", True

        if gear_id == "band_reservation_live_sync":
            res_fn = getattr(self._runtime, "sync_band_live_reservations", None)
            if not callable(res_fn):
                return "NOOP", "밴드 예약 동기화 서비스 미연결", False
            res = res_fn(background=True)
            data = res if isinstance(res, dict) else {}
            live_cnt = int(data.get("live_reserved_count", 0) or 0)
            promoted = int(data.get("promoted_published", 0) or 0)
            cancelled = int(data.get("cancelled_on_band", 0) or 0)
            deduped = int(data.get("deduped_existing", 0) or 0)
            superseded = int(data.get("superseded_posts", 0) or 0)
            mutated = bool(promoted or cancelled or deduped or superseded)
            return (
                "OK",
                f"밴드 예약 대조(실예약 {live_cnt} · 발행전환 {promoted} · 취소 {cancelled})",
                mutated,
            )

        if gear_id == "band_30d_full_reconcile":
            full_fn = getattr(self._runtime, "import_band_30d_ledger", None)
            if not callable(full_fn):
                return "NOOP", "밴드 30일 대조 서비스 미연결", False
            res = full_fn(days=30, background=True)
            data = res if isinstance(res, dict) else {}
            deleted = int(data.get("deleted_posts", 0) or 0)
            superseded = int(data.get("superseded_duplicate_posts", 0) or 0)
            total = int(data.get("total_posts", 0) or 0)
            return (
                "OK",
                f"밴드 30일 대조 {total}건 · 삭제정리 {deleted}건 · 중복정리 {superseded}건",
                bool(deleted or superseded or int(data.get("band_sold_synced", 0) or 0)),
            )

        if gear_id == "band_incremental_sync":
            inc_fn = getattr(self._runtime, "import_band_incremental_ledger", None)
            if not callable(inc_fn):
                inc_fn = getattr(self._runtime, "import_band_30d_ledger", None)
            if not callable(inc_fn):
                return "NOOP", "밴드 증분 서비스 미연결", False
            from nnos.ledger.band_rotation_repo import BandRotationRepository

            try:
                BandRotationRepository(self._db).purge_stale_scheduled_rotations()
            except Exception:
                pass
            result = inc_fn(days=3, background=True)
            data = result if isinstance(result, dict) else {}
            sold_synced = int(data.get("band_sold_synced", 0) or 0)
            matched = int(data.get("matched_skus", 0) or 0)
            total = int(data.get("total_posts", 0) or 0)
            mutated = sold_synced > 0 or int(data.get("linked_listings", 0) or 0) > 0
            return (
                "OK",
                f"밴드 3일 증분 {total}건 · 매칭 {matched}건 · 판매승격 {sold_synced}건",
                mutated,
            )

        if gear_id == "bunjang_sold_sync":
            sold_fn = getattr(self._runtime, "run_bunjang_sync_sold", None)
            if not callable(sold_fn):
                return "NOOP", "번장 판매동기화 미연결", False
            sold_res = sold_fn()
            sold_cnt = (
                int(sold_res.get("newly_sold_count", 0) or 0)
                if isinstance(sold_res, dict)
                else 0
            )
            live_note = ""
            live_mutated = False
            live_fn = getattr(self._runtime, "sync_bunjang_live_listings", None)
            if callable(live_fn):
                try:
                    live_res = live_fn()
                    if isinstance(live_res, dict):
                        live_sold = int(live_res.get("sold_detected_count", 0) or 0)
                        live_hidden = int(live_res.get("hidden_count", 0) or 0)
                        live_visible = int(live_res.get("visible_count", 0) or 0)
                        live_unreg = int(live_res.get("unregistered_count", 0) or 0)
                        live_mutated = bool(
                            live_sold > 0 or int(live_res.get("auto_linked_count", 0) or 0) > 0
                        )
                        unreg_note = f"/미등록 {live_unreg}" if live_unreg > 0 else ""
                        live_note = (
                            f" · 실시간(노출 {live_visible}/숨김 {live_hidden}"
                            f"{unreg_note}/판매감지 {live_sold})"
                        )
                except Exception as exc:
                    logger.warning("번장 실시간 목록 동기화 보류: %s", exc)
            # Bidirectional loop: propagate Bunjang SOLD -> cancel/delete Band posts
            band_cleanup_note = ""
            if not is_in_damine_band_lockout(self.store_profile_id):
                reconcile_fn = getattr(
                    self._runtime, "reconcile_bunjang_sold_against_band", None
                )
                if callable(reconcile_fn):
                    try:
                        rec = reconcile_fn()
                        if isinstance(rec, dict):
                            deleted = int(rec.get("deleted_zero_comment_post_count", 0) or 0)
                            cancelled = int(rec.get("cancelled_queue_count", 0) or 0)
                            warned = int(rec.get("flagged_double_sale_warning_count", 0) or 0)
                        else:
                            deleted = int(
                                getattr(rec, "deleted_zero_comment_post_count", None)
                                or getattr(rec, "deleted_count", 0)
                                or 0
                            )
                            cancelled = int(getattr(rec, "cancelled_queue_count", 0) or 0)
                            warned = int(
                                getattr(rec, "flagged_double_sale_warning_count", None)
                                or getattr(rec, "warning_count", 0)
                                or 0
                            )
                        if deleted or cancelled or warned:
                            band_cleanup_note = (
                                f" · 밴드 정리(삭제 {deleted}/취소 {cancelled}/경고 {warned})"
                            )
                    except Exception as exc:
                        logger.warning("번장 판매→밴드 양방향 정리 보류: %s", exc)
            return (
                "OK",
                f"번장 판매완료 증분 동기화 완료(신규 {sold_cnt}건){live_note}{band_cleanup_note}",
                bool(sold_cnt > 0 or live_mutated),
            )

        if gear_id in {"band_7d_grace_cleanup", "band_3d_grace_cleanup"}:
            list_fn = getattr(
                self._runtime, "list_band_sold_bunjang_cleanup_targets", None
            )
            cleanup_fn = getattr(
                self._runtime, "cleanup_band_sold_bunjang_after_grace", None
            )
            if not callable(list_fn) or not callable(cleanup_fn):
                return "NOOP", "7일 경과 정리 서비스 미연결", False
            targets = list_fn(grace_days=7)
            eligible = [item for item in targets if isinstance(item, dict) and item.get("eligible")]
            if not eligible:
                return "NOOP", "7일 경과 삭제 대상 없음", False
            res = cleanup_fn(grace_days=7)
            deleted = int(res.get("deleted_count", 0) or 0) if isinstance(res, dict) else 0
            return "OK", f"7일 경과 번장 자동 삭제 {deleted}건", deleted > 0

        if gear_id == "ai_optimization_diagnose":
            from nnos.intelligence.auto_markdown import run_guardrailed_auto_markdown
            from nnos.intelligence.optimization_advisor import OptimizationAdvisor

            now_kst = self._now_provider()
            advisor = OptimizationAdvisor(self._db, now=now_kst)
            proposals = advisor.diagnose()
            auto_res = run_guardrailed_auto_markdown(
                self._db, self._runtime, now=now_kst
            )
            auto_approved = int(auto_res.get("approved_count") or 0)
            if auto_approved > 0:
                self._next_due["bunjang_dirty_push"] = now_kst
            if not proposals and auto_approved == 0:
                return "NOOP", "신규 AI 최적화 제안 없음", False
            auto_note = f" · 가드레일 자동인하 {auto_approved}건" if auto_approved > 0 else ""
            return "OK", f"학습 AI 진단 완료 (신규 제안 {len(proposals)}건{auto_note})", True

        return "NOOP", f"알 수 없는 기어: {gear_id}", False
