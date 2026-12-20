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
from nnos.domain.entities import Sku, generate_id, kst_now
from nnos.domain.enums import GenderTarget, SkuState
from nnos.ledger.mappers import row_to_listing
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
    learned_pricer: Any | None = None,
    policy: CashflowPolicy | None = None,
    manual_override: bool = False,
) -> tuple[int, str]:
    del policy
    is_synced_copy = (
        band_list_price_krw >= 15_000
        and base_list_price_krw > 0
        and band_list_price_krw == base_list_price_krw
    )
    prev_band_price = 0 if is_synced_copy else max(0, int(band_list_price_krw or 0))
    if manual_override and prev_band_price >= 1_000:
        return prev_band_price, f"수동 시작가 (이번 회차) {prev_band_price:,}원"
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
            prev_band_price_krw=prev_band_price,
            learned_pricer=learned_pricer,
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
    season_status: str = "SHOULDER",
) -> tuple[int, str]:
    """Compute high-end 6-factor 0..100 Band rotation AI score and concise Korean rationale."""
    reasons: list[str] = []

    # 1. Age decay pressure (0..30)
    if age_days >= 60:
        age_pts = 30
        reasons.append(f"장기체류 {age_days}일")
    elif age_days >= 30:
        age_pts = 27
        reasons.append(f"체류 {age_days}일")
    elif age_days >= 14:
        age_pts = 22
        reasons.append(f"체류 {age_days}일")
    elif age_days >= 7:
        age_pts = 14
        reasons.append(f"체류 {age_days}일")
    elif age_days >= 5:
        age_pts = 8
    else:
        age_pts = 0

    # 2. Bunjang liquidity stagnation (-8..+20)
    daily_views = float(views) / float(max(1, age_days))
    like_rate = float(likes) / float(max(1, views))
    if age_days >= 7 and daily_views < 1.5 and likes <= 1:
        stag_pts = 20
        reasons.append("번장 반응 정체")
    elif age_days >= 5 and views <= 15 and likes == 0:
        stag_pts = 14
        reasons.append("초기 저반응")
    elif likes >= 5 or (views >= 15 and like_rate >= 0.12):
        stag_pts = -8
        reasons.append("번장 인기")
    else:
        stag_pts = 6

    # 3. Band exposure & recycle balance (4..20)
    if exposure_count == 0:
        exp_pts = 20
        reasons.append("미노출")
    elif exposure_count == 1:
        exp_pts = 15
        reasons.append("재노출 1회")
    elif exposure_count == 2:
        exp_pts = 10
        reasons.append("재노출 2회")
    else:
        exp_pts = 4

    # 4. Seasonality golden-time (-8..+14)
    norm_season = str(season_status or "SHOULDER").strip().upper()
    if norm_season == "PEAK":
        season_pts = 14
        reasons.append("성수기")
    elif norm_season == "OFF_SEASON":
        season_pts = -8
    else:
        season_pts = 6

    # 5. Price elasticity & 40k+ markdown attractiveness (4..10)
    if current_price_krw >= 40_000:
        price_pts = 10
        reasons.append("4만원+ 감가")
    elif 10_000 <= current_price_krw < 40_000:
        price_pts = 8
    else:
        price_pts = 4

    # 6. Capital velocity bonus (0..6)
    if current_price_krw >= 40_000 and age_days >= 30:
        cap_pts = 6
    elif current_price_krw >= 25_000 and age_days >= 14:
        cap_pts = 3
    else:
        cap_pts = 0

    clamped = max(0, min(100, age_pts + stag_pts + exp_pts + season_pts + price_pts + cap_pts))
    reason_text = " · ".join(reasons[:3]) if reasons else "밴드 전환 적합"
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
    include_photos: bool = True,
    pricer: Any | None = None,
    captured_at: datetime | None = None,
) -> dict[str, Any]:
    """Return Band rotation candidates with Legacy OS tiering, sold guards, and 30+30 slots."""
    norm_sort = str(sort_by or "ai").strip().lower()
    if norm_sort not in VALID_ROTATION_SORTS:
        raise ValueError(f"Unsupported sort_by: {sort_by!r}")
    if norm_sort == "oldest":
        norm_sort = "age"
    now = captured_at or kst_now()
    cap = max(1, min(1000, int(limit)))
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
                 AND COALESCE(
                     json_extract(cl.channel_payload_json, '$.bunjang_remote_absent'), 0
                 ) = 0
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
        band_listings_by_sku: dict[str, list[Any]] = {sid: [] for sid in candidate_ids}
        if candidate_ids:
            candidate_set = set(candidate_ids)
            band_rows = conn.execute(
                """
                SELECT *
                FROM channel_listings
                WHERE LOWER(channel_code) = 'band';
                """
            ).fetchall()
            for br in band_rows:
                sid = str(br["sku_id"] or "")
                if sid in candidate_set:
                    band_listings_by_sku[sid].append(row_to_listing(br))

    if pricer is not None:
        learned_pricer = pricer
    else:
        from nnos.intelligence.band_market_pricer import BandLearnedPricer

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
        bunjang_reg_iso = str(payload.get("bunjang_registered_at") or "").strip()
        effective_since = bunjang_reg_iso or str(row["listed_since"] or "")
        age_days = _calc_age_days(effective_since, now)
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

        # Bunjang 5~7 day maturity guard for Bunjang-listed never-posted items
        # (existing Band items with exposure_count >= 1 remain counted under Band cooldown rules;
        # ANALYZED items not listed on Bunjang are immediately eligible for Band)
        eff_selectable = slot_info.selectable
        eff_tier = slot_info.tier
        eff_status_label = slot_info.status_label
        is_bunjang_listed = bool(row["bj_pid"]) or str(row["state"] or "").upper() == "LISTED"
        if exposure_count == 0 and eff_selectable and is_bunjang_listed:
            if age_days < 5:
                eff_selectable = False
                eff_tier = 9
                eff_status_label = f"신상 보호 ({age_days}일/5일 미만)"
            elif age_days < 7:
                if views <= 15 and likes == 0:
                    eff_status_label = f"조기 진입 ({age_days}일 · 저반응)"
                else:
                    eff_selectable = False
                    eff_tier = 8
                    eff_status_label = f"번장 활성 ({age_days}일/7일 대기)"

        raw_band_list_price = int(row["band_list_price_krw"] or 0)
        base_price_val = int(row["base_list_price_krw"] or 0)
        try:
            sku_attrs = json.loads(str(row["attributes_json"] or "{}") or "{}")
            if not isinstance(sku_attrs, dict):
                sku_attrs = {}
        except Exception:
            sku_attrs = {}
        is_synced_copy = (
            raw_band_list_price >= 15_000
            and base_price_val > 0
            and raw_band_list_price == base_price_val
        )
        manual_override = bool(sku_attrs.get("band_price_manual_override") is True)
        is_custom_band_price = (
            manual_override and raw_band_list_price >= 1_000 and not is_synced_copy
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
            base_list_price_krw=base_price_val,
            band_list_price_krw=raw_band_list_price or None,
        )
        band_price, price_reason = _suggest_band_price(
            current_price,
            raw_band_list_price,
            base_list_price_krw=base_price_val,
            sku=sku_obj,
            age_days=age_days,
            views=views,
            likes=likes,
            exposure_count=exposure_count,
            tier=market_tier,
            season_status=season_status,
            learned_pricer=learned_pricer,
            policy=policy,
            manual_override=manual_override,
        )

        ai_score, ai_reason = _score_band_recommendation(
            age_days=age_days,
            exposure_count=exposure_count,
            views=views,
            likes=likes,
            current_price_krw=current_price,
            season_status=season_status,
        )
        combined_reason = f"{eff_status_label} · {price_reason} · {ai_reason}"

        sku_photos = media_map.get(sku_id, [])
        photo_count = len(sku_photos)
        if include_photos:
            photos = _build_sku_photo_entries(store_id, sku_id, photo_count)
            thumb_url = photos[0]["thumb_url"] if photos else ""
        else:
            photos = []
            thumb_url = (
                _build_sku_photo_entries(store_id, sku_id, 1)[0]["thumb_url"]
                if photo_count > 0
                else ""
            )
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
                "band_list_price_krw": raw_band_list_price,
                "is_custom_band_price": is_custom_band_price,
                "price_reason": price_reason,
                "age_days": age_days,
                "views": views,
                "likes": likes,
                "exposure_count": exposure_count,
                "last_posted_at": (
                    latest_posted.isoformat(timespec="seconds") if latest_posted else ""
                ),
                "days_since_post": slot_info.days_since_post,
                "rotation_tier": eff_tier,
                "rotation_status_label": eff_status_label,
                "selectable": eff_selectable,
                "rotation_status": str(row["rotation_status"] or "ELIGIBLE"),
                "preferred_slot": preferred_slot,
                "planned_account": "",
                "in_auto_batch": False,
                "ai_recommend_score": ai_score,
                "ai_reason": combined_reason,
                "reason": combined_reason,
                "thumbnail_url": thumb_url,
                "photo_count": photo_count,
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
    default_reserved = 0
    slot2_reserved = 0
    reserved_ledger: list[dict[str, Any]] = []
    with db.read_connection() as conn:
        res_rows = conn.execute(
            """
            SELECT COALESCE(account_id, 'default') AS account_id, COUNT(*) AS cnt
            FROM channel_listings
            WHERE LOWER(channel_code) = 'band'
              AND listing_status = 'RESERVED'
            GROUP BY COALESCE(account_id, 'default');
            """
        ).fetchall()
        for rr in res_rows:
            aid = str(rr["account_id"] or "default").strip().lower()
            cnt_val = int(rr["cnt"] or 0)
            if aid == "slot2":
                slot2_reserved += cnt_val
            else:
                default_reserved += cnt_val

        res_ledger_rows = conn.execute(
            """
            SELECT cl.sku_id,
                   COALESCE(s.sku_code, cl.sku_id) AS sku_code,
                   COALESCE(s.title, '') AS title,
                   COALESCE(cl.account_id, 'default') AS account_id,
                   COALESCE(cl.listed_price_krw, 0) AS listed_price_krw,
                   COALESCE(
                       json_extract(cl.channel_payload_json, '$.scheduled_for_kst'),
                       ''
                   ) AS scheduled_for_kst,
                   COALESCE(cl.updated_at, '') AS updated_at
            FROM channel_listings AS cl
            LEFT JOIN skus AS s
              ON s.sku_id = cl.sku_id
            WHERE LOWER(cl.channel_code) = 'band'
              AND cl.listing_status = 'RESERVED'
            ORDER BY COALESCE(
                json_extract(cl.channel_payload_json, '$.scheduled_for_kst'),
                cl.updated_at
            ) ASC;
            """
        ).fetchall()
        for rlr in res_ledger_rows:
            reserved_ledger.append(
                {
                    "sku_id": str(rlr["sku_id"] or ""),
                    "sku_code": str(rlr["sku_code"] or ""),
                    "title": str(rlr["title"] or ""),
                    "account_id": str(rlr["account_id"] or "default"),
                    "listed_price_krw": int(rlr["listed_price_krw"] or 0),
                    "scheduled_for_kst": str(rlr["scheduled_for_kst"] or ""),
                }
            )

    reserved_summary = {
        "count": len(reserved_ledger),
        "price_sum_krw": sum(int(item.get("listed_price_krw") or 0) for item in reserved_ledger),
    }
    account_slots = {
        "default": {
            "used": default_reserved,
            "limit": 30,
            "remaining": max(0, 30 - default_reserved),
        },
        "slot2": {
            "used": slot2_reserved,
            "limit": 30,
            "remaining": max(0, 30 - slot2_reserved),
        },
    }
    return {
        "store_id": store_id,
        "sort_by": norm_sort,
        "include_unlisted": bool(include_unlisted),
        "captured_at": now.isoformat(),
        "total_count": len(all_ordered),
        "returned_count": len(sliced),
        "tier_counts": tier_counts,
        "account_slots": account_slots,
        "reserved_ledger": reserved_ledger,
        "reserved_summary": reserved_summary,
        "defaults": {
            "schedule_date": now.date().isoformat(),
            "start_time": "10:00",
            "interval_minutes": 0,
            "account_mode": "both",
        },
        "items": sliced,
    }


def _append_rotation_price_audit_event(
    conn: Any,
    *,
    sku_id: str,
    state_str: str,
    ts: str,
    payload: dict[str, Any],
) -> None:
    conn.execute(
        """
        INSERT INTO sku_events (
            event_id, sku_id, from_state, to_state,
            event_type, actor, correlation_id, payload_json, created_at
        ) VALUES (?, ?, ?, ?, 'SKU_EDITED', 'admin_rotation', ?, ?, ?);
        """,
        (
            generate_id("evt"),
            sku_id,
            state_str,
            state_str,
            generate_id("rotprice"),
            json.dumps(payload, ensure_ascii=False),
            ts,
        ),
    )


def update_skus_band_start_price(
    db: Any,
    sku_ids: list[str],
    start_price_krw: int | None = None,
    *,
    discount_pct: float | None = None,
) -> int:
    """Persist custom Band start price, apply Bunjang discount_pct, or reset to AI (None/0)."""
    clean_ids = list(dict.fromkeys(str(s).strip() for s in (sku_ids or []) if str(s or "").strip()))
    if not clean_ids:
        return 0
    ts = kst_now().isoformat()
    placeholders = ",".join("?" for _ in clean_ids)

    if discount_pct is not None:
        pct = max(10.0, min(90.0, float(discount_pct)))
        updated = 0
        with db.write_transaction() as conn:
            rows = conn.execute(
                f"""
                SELECT s.sku_id,
                       s.state,
                       COALESCE(cl.listed_price_krw, s.base_list_price_krw, 0) AS ref_price
                FROM skus AS s
                LEFT JOIN channel_listings AS cl
                  ON cl.sku_id = s.sku_id
                 AND LOWER(cl.channel_code) = 'bunjang'
                 AND cl.listing_status = 'ACTIVE'
                WHERE s.sku_id IN ({placeholders})
                  AND s.state NOT IN ('SOLD', 'LIQUIDATED');
                """,
                tuple(clean_ids),
            ).fetchall()
            for r in rows:
                ref_price = int(r["ref_price"] or 0)
                if ref_price <= 0:
                    continue
                target = _snap_1000(int(round(ref_price * (100.0 - pct) / 100.0)))
                cur = conn.execute(
                    """
                    UPDATE skus
                    SET band_list_price_krw = ?,
                        attributes_json = json_set(
                            COALESCE(NULLIF(attributes_json, ''), '{}'),
                            '$.band_price_manual_override',
                            json('true')
                        ),
                        lock_version = lock_version + 1,
                        updated_at = ?
                    WHERE sku_id = ?
                      AND state NOT IN ('SOLD', 'LIQUIDATED');
                    """,
                    (target, ts, str(r["sku_id"])),
                )
                if int(cur.rowcount or 0) > 0:
                    updated += int(cur.rowcount or 0)
                    _append_rotation_price_audit_event(
                        conn,
                        sku_id=str(r["sku_id"]),
                        state_str=str(r["state"] or "LISTED"),
                        ts=ts,
                        payload={
                            "field": "band_list_price_krw",
                            "mode": "discount_pct",
                            "discount_pct": pct,
                            "band_list_price_krw": target,
                        },
                    )
        return updated

    if start_price_krw is None or int(start_price_krw) <= 0:
        with db.write_transaction() as conn:
            target_rows = conn.execute(
                f"""
                SELECT sku_id, state
                FROM skus
                WHERE sku_id IN ({placeholders})
                  AND state NOT IN ('SOLD', 'LIQUIDATED');
                """,
                tuple(clean_ids),
            ).fetchall()
            cur = conn.execute(
                f"""
                UPDATE skus
                SET band_list_price_krw = 0,
                    attributes_json = json_remove(
                        COALESCE(NULLIF(attributes_json, ''), '{{}}'),
                        '$.band_price_manual_override'
                    ),
                    lock_version = lock_version + 1,
                    updated_at = ?
                WHERE sku_id IN ({placeholders})
                  AND state NOT IN ('SOLD', 'LIQUIDATED');
                """,
                (ts, *clean_ids),
            )
            for tr in target_rows:
                _append_rotation_price_audit_event(
                    conn,
                    sku_id=str(tr["sku_id"]),
                    state_str=str(tr["state"] or "LISTED"),
                    ts=ts,
                    payload={"field": "band_list_price_krw", "mode": "reset_ai"},
                )
            return int(cur.rowcount or 0)

    snapped = max(1_000, int(round(int(start_price_krw) / 1_000.0)) * 1_000)
    with db.write_transaction() as conn:
        target_rows = conn.execute(
            f"""
            SELECT sku_id, state
            FROM skus
            WHERE sku_id IN ({placeholders})
              AND state NOT IN ('SOLD', 'LIQUIDATED');
            """,
            tuple(clean_ids),
        ).fetchall()
        cur = conn.execute(
            f"""
            UPDATE skus
            SET band_list_price_krw = ?,
                attributes_json = json_set(
                    COALESCE(NULLIF(attributes_json, ''), '{{}}'),
                    '$.band_price_manual_override',
                    json('true')
                ),
                lock_version = lock_version + 1,
                updated_at = ?
            WHERE sku_id IN ({placeholders})
              AND state NOT IN ('SOLD', 'LIQUIDATED');
            """,
            (snapped, ts, *clean_ids),
        )
        for tr in target_rows:
            _append_rotation_price_audit_event(
                conn,
                sku_id=str(tr["sku_id"]),
                state_str=str(tr["state"] or "LISTED"),
                ts=ts,
                payload={
                    "field": "band_list_price_krw",
                    "mode": "manual",
                    "band_list_price_krw": snapped,
                },
            )
        return int(cur.rowcount or 0)


__all__ = [
    "VALID_ROTATION_SORTS",
    "list_bunjang_rotation_candidates",
    "update_skus_band_start_price",
]
