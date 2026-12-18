"""Zero-Qt SQLite repository for Mobile Bunjang -> Band Rotation Candidates (PR-92)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from nnos.domain.band_rotation_planner import (
    assign_two_account_slots,
    classify_rotation_slot,
    inspect_band_listings_for_rotation,
    interleave_rotation_batch,
)
from nnos.domain.entities import Sku, kst_now
from nnos.domain.enums import ChannelCode, GenderTarget, SkuState
from nnos.intelligence.band_market_pricer import BandLearnedPricer
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.mobile_pickup_repo import _build_sku_photo_entries, _load_sku_media_map
from nnos.services.band_rotation_queries import (
    load_band_ledger_exposure_history,
    load_sold_or_unavailable_sku_ids,
)
from nnos.services.cashflow_models import (
    CashflowPolicy,
    compute_band_ai_price_with_rationale,
)

VALID_ROTATION_SORTS = frozenset(
    {"tier", "ai", "age", "oldest", "price_asc", "price_desc"}
)


def _safe_json_dict(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _calc_age_days(iso_ts: str, now: datetime) -> int:
    text = str(iso_ts or "").strip()
    if len(text) < 10:
        return 0
    try:
        base_date = datetime.fromisoformat(text[:10]).date()
        return max(0, (now.date() - base_date).days)
    except ValueError:
        return 0


def _snap_1000(amount: int) -> int:
    return max(3_000, int(round(amount / 1_000.0)) * 1_000)


def _suggest_band_price(
    current_price_krw: int,
    band_list_price_krw: int,
    *,
    base_list_price_krw: int = 0,
    sku: Sku | None = None,
    age_days: int = 0,
    views: int = 0,
    likes: int = 0,
    exposure_count: int = 0,
    tier: str = "NON_MAINSTREAM",
    season_status: str = "SHOULDER",
    learned_pricer: BandLearnedPricer | None = None,
    policy: CashflowPolicy | None = None,
) -> tuple[int, str]:
    del learned_pricer, policy
    is_synced_copy = (
        band_list_price_krw >= 15_000
        and base_list_price_krw > 0
        and band_list_price_krw == base_list_price_krw
    )
    if band_list_price_krw >= 1_000 and not is_synced_copy:
        return int(band_list_price_krw), f"기존 지정가 {int(band_list_price_krw):,}원"
    if sku is not None:
        return compute_band_ai_price_with_rationale(
            sku,
            tier=tier,
            current_price=int(current_price_krw or 0),
            age_days=age_days,
            views=views,
            likes=likes,
            exposure_count=exposure_count,
            season_status=season_status,
        )
    if current_price_krw <= 0:
        return 5_000, "일반 의류 기본가 5,000원"
    return 5_000, "일반 의류 기본가 5,000원"


def _score_band_recommendation(
    *,
    age_days: int,
    exposure_count: int,
    views: int,
    likes: int,
    current_price_krw: int,
) -> tuple[int, str]:
    """Compute transparent 0..100 Band rotation recommendation score and concise Korean reason."""
    score = 20
    reasons: list[str] = []

    if age_days >= 30:
        score += 40
        reasons.append(f"장기 체류 {age_days}일")
    elif age_days >= 14:
        score += 28
        reasons.append(f"체류 {age_days}일")
    elif age_days >= 7:
        score += 15
        reasons.append(f"체류 {age_days}일")

    if exposure_count == 0:
        score += 20
        reasons.append("밴드 미노출")
    elif exposure_count == 1:
        score += 8
        reasons.append("밴드 1회 노출")
    else:
        score -= min(15, exposure_count * 5)

    if age_days >= 10 and views <= 15 and likes <= 1:
        score += 12
        reasons.append("번장 반응 정체")
    elif likes >= 5:
        score -= 8

    if 10_000 <= current_price_krw <= 45_000:
        score += 8
        reasons.append("밴드 적합 가격대")

    clamped = max(0, min(100, score))
    reason_text = " · ".join(reasons[:2]) if reasons else "밴드 전환 가능"
    return clamped, reason_text


def _parse_iso_dt(value: str | None) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _max_dt(*values: datetime | None) -> datetime | None:
    valid = [v for v in values if v is not None]
    return max(valid) if valid else None


def list_bunjang_rotation_candidates(
    db: Any,
    *,
    store_id: str,
    sort_by: str = "ai",
    limit: int = 80,
    search: str = "",
    include_unlisted: bool = True,
    captured_at: datetime | None = None,
) -> dict[str, Any]:
    """Return Band rotation candidates with Legacy OS tiering, sold guards, and 30+30 slots."""
    norm_sort = str(sort_by or "ai").strip().lower()
    if norm_sort not in VALID_ROTATION_SORTS:
        raise ValueError(f"Unsupported sort_by: {sort_by!r}")
    if norm_sort == "oldest":
        norm_sort = "age"
    now = captured_at or kst_now()
    cap = max(1, min(300, int(limit)))
    q = str(search or "").strip().lower()
    policy = CashflowPolicy()

    sold_ids = load_sold_or_unavailable_sku_ids(db)
    ledger_exposure = load_band_ledger_exposure_history(db)

    join_clause = (
        "LEFT JOIN channel_listings AS cl"
        if include_unlisted
        else "JOIN channel_listings AS cl"
    )
    with db.read_connection() as conn:
        rows = list(
            conn.execute(
                f"""
                SELECT s.sku_id,
                       s.sku_code,
                       s.state,
                       s.title,
                       s.brand,
                       s.size,
                       s.category,
                       s.gender_target,
                       s.base_list_price_krw,
                       s.band_list_price_krw,
                       s.attributes_json,
                       COALESCE(NULLIF(s.first_listed_at, ''), s.sourced_at) AS listed_since,
                       cl.listed_price_krw AS bj_listed_price_krw,
                       cl.remote_listing_id AS bj_pid,
                       cl.channel_payload_json AS bj_payload_json,
                       COALESCE(brs.exposure_count, 0) AS exposure_count,
                       COALESCE(brs.last_posted_at, '') AS brs_last_posted_at,
                       COALESCE(brs.next_account_slot, 'default') AS next_account_slot,
                       COALESCE(brs.rotation_status, 'ELIGIBLE') AS rotation_status
                FROM skus AS s
                {join_clause}
                  ON cl.sku_id = s.sku_id
                 AND LOWER(cl.channel_code) = 'bunjang'
                 AND cl.listing_status = 'ACTIVE'
                LEFT JOIN band_rotation_state AS brs
                  ON brs.sku_id = s.sku_id
                WHERE s.state IN ('LISTED', 'ROTATING', 'ANALYZED')
                ORDER BY listed_since ASC;
                """
            ).fetchall()
        )

        candidate_ids = [
            str(r["sku_id"]) for r in rows if str(r["sku_id"]) not in sold_ids
        ]
        media_map = _load_sku_media_map(conn, candidate_ids)

    listing_repo = ListingRepository(db)
    band_listings_by_sku: dict[str, list[Any]] = {}
    for sku_id in candidate_ids:
        band_listings_by_sku[sku_id] = [
            lst
            for lst in listing_repo.list_for_sku(sku_id)
            if lst.channel_code is ChannelCode.BAND
        ]

    learned_pricer = BandLearnedPricer(db)
    try:
        learned_pricer.prepare(
            [
                Sku(
                    sku_id=str(r["sku_id"]),
                    sku_code=str(r["sku_code"] or str(r["sku_id"])),
                    content_uid=str(r["sku_id"]),
                    state=SkuState(str(r["state"] or "LISTED")),
                    title=str(r["title"] or ""),
                    brand=str(r["brand"] or ""),
                    size=str(r["size"] or "Free"),
                    category=str(r["category"] or "기타"),
                    gender_target=GenderTarget(str(r["gender_target"] or "WOMEN")),
                )
                for r in rows
                if str(r["sku_id"]) not in sold_ids
            ],
            days=60,
        )
    except Exception:
        learned_pricer = None

    items: list[dict[str, Any]] = []
    for row in rows:
        sku_id = str(row["sku_id"])
        if sku_id in sold_ids:
            continue
        if str(row["rotation_status"] or "").upper() == "SOLD":
            continue
        title = str(row["title"] or "상품명 미상")
        brand = str(row["brand"] or "")
        size = str(row["size"] or "Free")
        category = str(row["category"] or "기타")
        gender_raw = str(row["gender_target"] or "WOMEN").upper()
        try:
            gender_enum = GenderTarget(gender_raw)
        except ValueError:
            gender_enum = GenderTarget.WOMEN
        sku_code = str(row["sku_code"] or "")
        if q:
            hay = f"{title} {brand} {size} {sku_code}".lower()
            if q not in hay:
                continue

        payload = _safe_json_dict(row["bj_payload_json"])
        attrs = _safe_json_dict(row["attributes_json"])
        views = int(
            payload.get("views")
            or payload.get("view_count")
            or attrs.get("bunjang_views")
            or 0
        )
        likes = int(
            payload.get("likes")
            or payload.get("favorite_count")
            or attrs.get("bunjang_likes")
            or 0
        )
        market_tier = str(attrs.get("market_tier") or "NON_MAINSTREAM").strip().upper()
        season_status = str(attrs.get("season_status") or "SHOULDER").strip().upper()
        age_days = _calc_age_days(str(row["listed_since"] or ""), now)
        current_price = int(row["bj_listed_price_krw"] or row["base_list_price_krw"] or 0)

        listing_info = inspect_band_listings_for_rotation(
            band_listings_by_sku.get(sku_id, ()),
            now_kst=now,
        )
        ledger_cnt, ledger_dt = ledger_exposure.get(sku_id, (0, None))
        exposure_count = max(
            int(row["exposure_count"] or 0),
            int(listing_info.past_post_count or 0),
            int(ledger_cnt or 0),
        )
        latest_posted = _max_dt(
            _parse_iso_dt(row["brs_last_posted_at"]),
            listing_info.latest_posted_at,
            ledger_dt,
        )
        slot_info = classify_rotation_slot(
            exposure_count=exposure_count,
            last_posted_at=latest_posted,
            has_active_future_reservation=listing_info.has_active_future_reservation,
            active_reservation_at=listing_info.active_reservation_scheduled_at,
            now_kst=now,
            cooldown_days=7,
        )

        sku_obj = Sku(
            sku_id=sku_id,
            sku_code=sku_code or sku_id,
            content_uid=sku_id,
            state=SkuState(str(row["state"] or "LISTED")),
            title=title,
            brand=brand,
            size=size,
            category=category,
            gender_target=gender_enum,
            base_list_price_krw=int(row["base_list_price_krw"] or 0),
            band_list_price_krw=int(row["band_list_price_krw"] or 0) or None,
        )
        band_price, price_reason = _suggest_band_price(
            current_price,
            int(row["band_list_price_krw"] or 0),
            base_list_price_krw=int(row["base_list_price_krw"] or 0),
            sku=sku_obj,
            age_days=age_days,
            views=views,
            likes=likes,
            exposure_count=exposure_count,
            tier=market_tier,
            season_status=season_status,
            learned_pricer=learned_pricer,
            policy=policy,
        )

        ai_score, ai_reason = _score_band_recommendation(
            age_days=age_days,
            exposure_count=exposure_count,
            views=views,
            likes=likes,
            current_price_krw=current_price,
        )
        combined_reason = f"{slot_info.status_label} · {price_reason} · {ai_reason}"

        sku_photos = media_map.get(sku_id, [])
        photos = _build_sku_photo_entries(store_id, sku_id, len(sku_photos))
        preferred_slot = (
            "slot2" if str(row["next_account_slot"] or "") == "slot2" else "default"
        )

        items.append(
            {
                "sku_id": sku_id,
                "sku_code": sku_code,
                "bj_pid": str(row["bj_pid"] or ""),
                "bunjang_pid": str(row["bj_pid"] or ""),
                "bunjang_active": bool(row["bj_pid"]),
                "title": title,
                "brand": brand,
                "size": size,
                "category": category,
                "gender_target": gender_enum.value,
                "current_price_krw": current_price,
                "suggested_band_price_krw": band_price,
                "band_list_price_krw": int(row["band_list_price_krw"] or 0),
                "age_days": age_days,
                "views": views,
                "likes": likes,
                "exposure_count": exposure_count,
                "last_posted_at": (
                    latest_posted.isoformat(timespec="seconds") if latest_posted else ""
                ),
                "days_since_post": slot_info.days_since_post,
                "rotation_tier": slot_info.tier,
                "rotation_status_label": slot_info.status_label,
                "selectable": slot_info.selectable,
                "rotation_status": str(row["rotation_status"] or "ELIGIBLE"),
                "preferred_slot": preferred_slot,
                "planned_account": "",
                "in_auto_batch": False,
                "ai_recommend_score": ai_score,
                "ai_reason": combined_reason,
                "reason": combined_reason,
                "thumbnail_url": photos[0]["thumb_url"] if photos else "",
                "photo_count": len(photos),
                "photos": photos,
            }
        )

    selectable_items = [it for it in items if it["selectable"]]
    locked_items = [it for it in items if not it["selectable"]]

    if norm_sort in {"tier", "ai"}:
        selectable_items.sort(
            key=lambda it: (
                it["rotation_tier"],
                -it["ai_recommend_score"],
                -it["age_days"],
                it["exposure_count"],
                it["sku_id"],
            )
        )
    elif norm_sort == "age":
        selectable_items.sort(
            key=lambda it: (it["age_days"], it["ai_recommend_score"]),
            reverse=True,
        )
    elif norm_sort == "price_asc":
        selectable_items.sort(key=lambda it: (it["current_price_krw"], -it["age_days"]))
    else:
        selectable_items.sort(
            key=lambda it: (it["current_price_krw"], it["age_days"]),
            reverse=True,
        )

    locked_items.sort(key=lambda it: (it["rotation_tier"], it["sku_id"]))

    if norm_sort in {"tier", "ai"} and selectable_items:
        planned_top = interleave_rotation_batch(
            selectable_items,
            key_fn=lambda it: (it["brand"], it["category"], it["gender_target"]),
            max_count=60,
        )
        planned_ids = {it["sku_id"] for it in planned_top}
        remaining_selectable = [it for it in selectable_items if it["sku_id"] not in planned_ids]
        ordered_selectable = [*planned_top, *remaining_selectable]
    else:
        ordered_selectable = selectable_items

    account_assignments = assign_two_account_slots(
        ordered_selectable[:60],
        preferred_slot_fn=lambda it: it["preferred_slot"],
        per_account=30,
    )
    for it, slot_name in account_assignments:
        it["planned_account"] = "계정2" if slot_name == "slot2" else "계정1"
        it["in_auto_batch"] = True

    all_ordered = [*ordered_selectable, *locked_items]
    sliced = all_ordered[:cap]
    tier_counts = {
        "new": sum(1 for it in all_ordered if it["rotation_tier"] == 0),
        "recycle_7d": sum(1 for it in all_ordered if it["rotation_tier"] == 1),
        "refill_3d": sum(1 for it in all_ordered if it["rotation_tier"] == 2),
        "fill_60": sum(1 for it in all_ordered if it["rotation_tier"] == 3),
        "locked": len(locked_items),
        "selectable": len(ordered_selectable),
    }
    return {
        "store_id": store_id,
        "sort_by": norm_sort,
        "include_unlisted": bool(include_unlisted),
        "captured_at": now.isoformat(),
        "total_count": len(all_ordered),
        "returned_count": len(sliced),
        "tier_counts": tier_counts,
        "defaults": {
            "schedule_date": now.date().isoformat(),
            "start_time": "10:00",
            "interval_minutes": 10,
            "account_mode": "both",
        },
        "items": sliced,
    }


def update_skus_band_start_price(
    db: Any,
    sku_ids: list[str],
    start_price_krw: int,
) -> int:
    """Persist user-chosen Band starting price on selected SKUs before reservation publish."""
    if not sku_ids or start_price_krw <= 0:
        return 0
    ts = kst_now().isoformat()
    placeholders = ",".join("?" for _ in sku_ids)
    with db.write_connection() as conn:
        cur = conn.execute(
            f"""
            UPDATE skus
            SET band_list_price_krw = ?,
                lock_version = lock_version + 1,
                updated_at = ?
            WHERE sku_id IN ({placeholders})
              AND state NOT IN ('SOLD', 'LIQUIDATED');
            """,
            (int(start_price_krw), ts, *sku_ids),
        )
        return int(cur.rowcount or 0)


__all__ = [
    "VALID_ROTATION_SORTS",
    "list_bunjang_rotation_candidates",
    "update_skus_band_start_price",
]
