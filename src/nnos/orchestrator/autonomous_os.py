"""High-End AI Autonomous OS Kernel: Observe -> Diagnose -> Plan -> Act -> Verify."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from nnos.domain.band_rotation_planner import parse_kst_datetime
from nnos.domain.entities import KST, kst_now
from nnos.ledger.band_head import (
    count_band_duplicate_active_posts,
    deduplicate_active_band_posts,
    purge_expired_archived_band_records,
)
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.bunjang_head import (
    count_bunjang_duplicate_listings,
    deduplicate_bunjang_listings,
    purge_expired_archived_bunjang_listings,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_head import (
    count_sku_state_mismatches,
    reconcile_sku_state_invariants,
)
from nnos.ledger.store_snapshot import read_store_snapshot


@dataclass(frozen=True, slots=True)
class DriftDiagnosis:
    """Real-time SSOT drift & autonomous health snapshot."""

    bunjang_duplicate_listings: int = 0
    sku_state_mismatches: int = 0
    band_duplicate_active_posts: int = 0
    band_stale_reserved_rows: int = 0
    unhidden_cross_channel_sold: int = 0
    unlinked_band_posts: int = 0
    bunjang_dirty_count: int = 0
    bunjang_remote_absent_count: int = 0
    snapshot_invariant_ok: bool = True
    total_drift: int = 0
    health_score: int = 100
    recommended_gear_id: str = ""
    policy_reason: str = "원장 드리프트 0건 · 정상 자율 가동"
    band_reserved_synced_at: str = ""
    diagnosed_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "bunjang_duplicate_listings": self.bunjang_duplicate_listings,
            "sku_state_mismatches": self.sku_state_mismatches,
            "band_duplicate_active_posts": self.band_duplicate_active_posts,
            "band_stale_reserved_rows": self.band_stale_reserved_rows,
            "unhidden_cross_channel_sold": self.unhidden_cross_channel_sold,
            "unlinked_band_posts": self.unlinked_band_posts,
            "bunjang_dirty_count": self.bunjang_dirty_count,
            "bunjang_remote_absent_count": self.bunjang_remote_absent_count,
            "snapshot_invariant_ok": self.snapshot_invariant_ok,
            "total_drift": self.total_drift,
            "health_score": self.health_score,
            "recommended_gear_id": self.recommended_gear_id,
            "policy_reason": self.policy_reason,
            "band_reserved_synced_at": self.band_reserved_synced_at,
            "diagnosed_at": self.diagnosed_at,
        }


def _count_unhidden_cross_channel_sold(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        """
        SELECT COUNT(DISTINCT s.sku_id) AS cnt
        FROM skus AS s
        JOIN channel_listings AS l ON l.sku_id = s.sku_id
        WHERE s.state = 'SOLD'
          AND LOWER(COALESCE(s.sold_channel, '')) NOT IN ('', 'bunjang')
          AND COALESCE(json_extract(s.attributes_json, '$.bunjang_deleted_after_3d'), 0) = 0
          AND LOWER(l.channel_code) = 'bunjang'
          AND COALESCE(l.remote_listing_id, '') != ''
          AND l.listing_status = 'ACTIVE'
          AND COALESCE(json_extract(l.channel_payload_json, '$.bunjang_hidden'),
                       json_extract(l.channel_payload_json, '$.hidden'),
                       json_extract(s.attributes_json, '$.bunjang_hidden'), 0) = 0;
        """
    ).fetchone()
    return int(row["cnt"] or 0) if row is not None else 0


def _count_stale_band_reserved(conn: sqlite3.Connection, ref: datetime) -> int:
    rows = conn.execute(
        """
        SELECT channel_payload_json, last_synced_at, updated_at
        FROM channel_listings
        WHERE LOWER(channel_code) = 'band'
          AND listing_status = 'RESERVED';
        """
    ).fetchall()
    stale = 0
    for row in rows:
        try:
            payload = json.loads(str(row["channel_payload_json"] or "{}"))
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        sched_dt = parse_kst_datetime(payload.get("scheduled_for_kst"))
        if sched_dt is not None and sched_dt <= ref:
            stale += 1
            continue
        synced_dt = parse_kst_datetime(
            payload.get("band_reserved_synced_at") or row["last_synced_at"]
        )
        if synced_dt is None or (ref - synced_dt) > timedelta(hours=2):
            stale += 1
    return stale


def _count_dirty_bunjang_skus(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        """
        SELECT COUNT(DISTINCT l.sku_id) AS cnt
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
    ).fetchone()
    return int(row["cnt"] or 0) if row is not None else 0


def _count_bunjang_remote_absent_skus(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        """
        SELECT COUNT(DISTINCT s.sku_id) AS cnt
        FROM skus AS s
        JOIN channel_listings AS l ON l.sku_id = s.sku_id
        WHERE UPPER(l.channel_code) = 'BUNJANG'
          AND l.listing_status = 'RECONCILE_REQUIRED'
          AND COALESCE(json_extract(s.attributes_json, '$.bunjang_remote_absent'), 0) = 1
          AND s.state NOT IN ('SOLD', 'LIQUIDATED');
        """
    ).fetchone()
    return int(row["cnt"] or 0) if row is not None else 0


def diagnose_store_drift(
    db: LedgerDatabase,
    *,
    now: datetime | None = None,
) -> DriftDiagnosis:
    """Observe DB state across all 3 heads and compute AI priority & health score."""
    ref = now or kst_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=KST)
    else:
        ref = ref.astimezone(KST)
    now_iso = ref.isoformat(timespec="seconds")

    with db.read_connection() as conn:
        bj_dups = count_bunjang_duplicate_listings(conn)
        sku_mismatch = count_sku_state_mismatches(conn)
        band_dups = count_band_duplicate_active_posts(conn)
        band_stale_res = _count_stale_band_reserved(conn, ref)
        unhidden_sold = _count_unhidden_cross_channel_sold(conn)
        bj_dirty = _count_dirty_bunjang_skus(conn)
        bj_absent = _count_bunjang_remote_absent_skus(conn)
        snap = read_store_snapshot(conn, now=ref)

    inv_ok = (
        snap.total_skus == snap.active_skus + snap.sold_skus
        and snap.active_skus >= (snap.both + snap.bunjang_only + snap.unlisted)
    )
    unlinked_band = int(getattr(snap, "unlinked_band_posts", 0) or 0)
    total_drift = (
        bj_dups
        + sku_mismatch
        + band_dups
        + band_stale_res
        + unhidden_sold
        + unlinked_band
        + bj_dirty
        + bj_absent
        + (0 if inv_ok else 1)
    )

    penalty = (
        unhidden_sold * 15
        + sku_mismatch * 10
        + min(25, bj_dups * 2)
        + min(25, band_dups * 2)
        + min(20, band_stale_res)
        + min(15, unlinked_band)
        + min(15, bj_dirty * 3)
        + min(15, bj_absent * 3)
        + (0 if inv_ok else 20)
    )
    health_score = max(0, min(100, 100 - penalty))

    recommended = ""
    reason = "원장 드리프트 0건 · 정상 자율 가동"
    if unhidden_sold > 0:
        recommended = "band_sold_bunjang_hide"
        reason = f"타채널 판매 미숨김 {unhidden_sold}건 감지 → 번장 즉시 숨김 최우선 실행"
    elif (bj_dups + sku_mismatch + band_dups) > 0:
        recommended = "ssot_drift_self_heal"
        parts: list[str] = []
        if bj_dups:
            parts.append(f"번장 중복 {bj_dups}건")
        if sku_mismatch:
            parts.append(f"상태 불일치 {sku_mismatch}건")
        if band_dups:
            parts.append(f"밴드 중복 {band_dups}건")
        reason = f"{' · '.join(parts)} 감지 → 무부하 원장 자가치유 우선 실행"
    elif bj_dirty > 0:
        recommended = "bunjang_dirty_push"
        reason = f"번장 수정 미반영 {bj_dirty}건 감지 → 번장 자동 푸시 우선 실행"
    elif band_stale_res > 0:
        recommended = "band_reservation_live_sync"
        reason = f"밴드 예약 미확인/경과 {band_stale_res}건 → 실시간 예약 상태 대조 예정"
    elif not inv_ok:
        recommended = "ssot_drift_self_heal"
        reason = "원장 합계 항등식 오차 감지 → 자가치유 점검 필요"
    elif bj_absent > 0:
        reason = f"번장 원격 미존재 {bj_absent}건 감지 · 통합재고에서 확인/보관 필요"
    elif unlinked_band > 0:
        reason = f"1:1 미매칭 밴드 게시물 {unlinked_band}건 · 정규 주기에서 대조 예정"

    return DriftDiagnosis(
        bunjang_duplicate_listings=bj_dups,
        sku_state_mismatches=sku_mismatch,
        band_duplicate_active_posts=band_dups,
        band_stale_reserved_rows=band_stale_res,
        unhidden_cross_channel_sold=unhidden_sold,
        unlinked_band_posts=unlinked_band,
        bunjang_dirty_count=bj_dirty,
        bunjang_remote_absent_count=bj_absent,
        snapshot_invariant_ok=inv_ok,
        total_drift=total_drift,
        health_score=health_score,
        recommended_gear_id=recommended,
        policy_reason=reason,
        band_reserved_synced_at=snap.band_reserved_synced_at,
        diagnosed_at=now_iso,
    )


def run_ssot_self_heal(
    db: LedgerDatabase,
    *,
    retention_days: int = 30,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Execute one atomic DB-only SSOT self-heal & 30-day archive auto-purge pass."""
    ref = now or kst_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=KST)
    else:
        ref = ref.astimezone(KST)
    now_iso = ref.isoformat(timespec="seconds")

    retro_notices = 0
    retro_titles = 0
    with db.write_transaction() as conn:
        sku_res = reconcile_sku_state_invariants(conn, now_iso=now_iso)
        bj_dedup = deduplicate_bunjang_listings(conn, now_iso=now_iso)
        band_dedup = deduplicate_active_band_posts(conn, now_iso=now_iso)
        bj_purged = purge_expired_archived_bunjang_listings(
            conn, retention_days=retention_days, now=ref
        )
        band_purged = purge_expired_archived_band_records(
            conn, retention_days=retention_days, now=ref
        )
        try:
            from nnos.channels.band.post_content import strip_category_breadcrumbs_from_title
            from nnos.ledger.band_ledger_repo import _BAND_NOTICE_RE

            for bp_row in conn.execute(
                "SELECT band_pid, title, body, list_price_krw, post_status "
                "FROM band_ledger_posts WHERE UPPER(COALESCE(post_status, '')) NOT IN ('NOTICE', 'DELETED', 'ENDED', 'CANCELLED');"
            ).fetchall():
                title_s = str(bp_row["title"] or "")
                body_s = str(bp_row["body"] or "")
                price_i = int(bp_row["list_price_krw"] or 0)
                if price_i <= 0 and (_BAND_NOTICE_RE.search(title_s) or _BAND_NOTICE_RE.search(body_s)):
                    conn.execute(
                        "UPDATE band_ledger_posts SET post_status = 'NOTICE', updated_at = ? WHERE band_pid = ?;",
                        (now_iso, bp_row["band_pid"]),
                    )
                    retro_notices += 1
                    continue
                cleaned_t = strip_category_breadcrumbs_from_title(title_s)
                if cleaned_t and cleaned_t != title_s:
                    conn.execute(
                        "UPDATE band_ledger_posts SET title = ?, updated_at = ? WHERE band_pid = ?;",
                        (cleaned_t, now_iso, bp_row["band_pid"]),
                    )
                    retro_titles += 1
            for s_row in conn.execute("SELECT sku_id, title FROM skus WHERE COALESCE(title, '') != '';").fetchall():
                st = str(s_row["title"] or "")
                ct = strip_category_breadcrumbs_from_title(st)
                if ct and ct != st:
                    conn.execute(
                        "UPDATE skus SET title = ?, updated_at = ? WHERE sku_id = ?;",
                        (ct, now_iso, s_row["sku_id"]),
                    )
                    retro_titles += 1
        except Exception:
            pass

    cross_linked = 0
    try:
        from nnos.intelligence.channel_cross_linker import ChannelCrossLinker

        xlink_res = ChannelCrossLinker(db).reconcile_band_to_skus(
            days=30, enable_visual_pass=False
        )
        cross_linked = int(xlink_res.get("newly_linked", 0) or 0)
    except Exception:
        cross_linked = 0

    stale_rot_reset = 0
    try:
        stale_rot_reset = BandRotationRepository(db).purge_stale_scheduled_rotations(now_kst=ref)
    except Exception:
        stale_rot_reset = 0

    total_changed = (
        int(sku_res.get("total_healed", 0))
        + int(bj_dedup.get("removed_rows", 0))
        + int(band_dedup.get("superseded_posts", 0))
        + int(bj_purged)
        + int(band_purged.get("purged_posts", 0))
        + int(band_purged.get("purged_listings", 0))
        + int(stale_rot_reset)
        + retro_notices
        + retro_titles
        + cross_linked
    )
    post_diag = diagnose_store_drift(db, now=ref)
    return {
        "healed_at": now_iso,
        "sku_state_healed": int(sku_res.get("total_healed", 0)),
        "bunjang_dup_removed": int(bj_dedup.get("removed_rows", 0)),
        "band_dup_superseded": int(band_dedup.get("superseded_posts", 0)),
        "bunjang_30d_purged": int(bj_purged),
        "band_30d_purged_posts": int(band_purged.get("purged_posts", 0)),
        "band_30d_purged_listings": int(band_purged.get("purged_listings", 0)),
        "stale_rotations_reset": int(stale_rot_reset),
        "retro_notices_classified": retro_notices,
        "retro_titles_cleaned": retro_titles,
        "cross_links_healed": cross_linked,
        "total_changed": total_changed,
        "post_diagnosis": post_diag.as_dict(),
    }


__all__ = [
    "DriftDiagnosis",
    "diagnose_store_drift",
    "run_ssot_self_heal",
]
