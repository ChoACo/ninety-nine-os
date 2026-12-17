"""Zero-Qt SQLite repository for Mobile Bunjang -> Band Rotation Candidates (PR-92)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from nnos.domain.entities import kst_now
from nnos.ledger.mobile_pickup_repo import _build_sku_photo_entries, _load_sku_media_map

VALID_ROTATION_SORTS = frozenset({"ai", "age", "oldest", "price_asc", "price_desc"})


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


def _suggest_band_price(current_price_krw: int, band_list_price_krw: int) -> int:
    if band_list_price_krw > 0:
        return int(band_list_price_krw)
    if current_price_krw <= 0:
        return 10_000
    raw = int(round(current_price_krw * 0.5))
    return max(5_000, min(30_000, _snap_1000(raw)))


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


def list_bunjang_rotation_candidates(
    db: Any,
    *,
    store_id: str,
    sort_by: str = "ai",
    limit: int = 80,
    search: str = "",
    captured_at: datetime | None = None,
) -> dict[str, Any]:
    """Return active Bunjang inventory candidates for mobile Band rotation selection."""
    norm_sort = str(sort_by or "ai").strip().lower()
    if norm_sort not in VALID_ROTATION_SORTS:
        raise ValueError(f"Unsupported sort_by: {sort_by!r}")
    if norm_sort == "oldest":
        norm_sort = "age"
    now = captured_at or kst_now()
    cap = max(1, min(200, int(limit)))
    q = str(search or "").strip().lower()

    with db.read_connection() as conn:
        rows = list(
            conn.execute(
                """
                SELECT s.sku_id,
                       s.sku_code,
                       s.title,
                       s.brand,
                       s.size,
                       s.category,
                       s.gender_target,
                       s.base_list_price_krw,
                       s.band_list_price_krw,
                       COALESCE(NULLIF(s.first_listed_at, ''), s.sourced_at) AS listed_since,
                       cl.listed_price_krw AS bj_listed_price_krw,
                       cl.remote_listing_id AS bj_pid,
                       cl.channel_payload_json AS bj_payload_json,
                       COALESCE(brs.exposure_count, 0) AS exposure_count,
                       COALESCE(brs.rotation_status, 'ELIGIBLE') AS rotation_status
                FROM skus AS s
                JOIN channel_listings AS cl
                  ON cl.sku_id = s.sku_id
                 AND LOWER(cl.channel_code) = 'bunjang'
                 AND cl.listing_status = 'ACTIVE'
                LEFT JOIN band_rotation_state AS brs
                  ON brs.sku_id = s.sku_id
                WHERE s.state IN ('LISTED', 'ROTATING', 'ANALYZED')
                  AND NOT EXISTS (
                      SELECT 1 FROM channel_listings AS cl_b
                      WHERE cl_b.sku_id = s.sku_id
                        AND LOWER(cl_b.channel_code) = 'band'
                        AND cl_b.listing_status IN ('RESERVED', 'ACTIVE', 'SOLD_HERE')
                  )
                ORDER BY listed_since ASC;
                """
            ).fetchall()
        )

        sku_ids = [str(r["sku_id"]) for r in rows]
        media_map = _load_sku_media_map(conn, sku_ids)

    items: list[dict[str, Any]] = []
    for row in rows:
        sku_id = str(row["sku_id"])
        title = str(row["title"] or "상품명 미상")
        brand = str(row["brand"] or "")
        size = str(row["size"] or "Free")
        sku_code = str(row["sku_code"] or "")
        if q:
            hay = f"{title} {brand} {size} {sku_code}".lower()
            if q not in hay:
                continue

        payload = _safe_json_dict(row["bj_payload_json"])
        views = int(payload.get("views") or payload.get("view_count") or 0)
        likes = int(payload.get("likes") or payload.get("favorite_count") or 0)
        age_days = _calc_age_days(str(row["listed_since"] or ""), now)
        current_price = int(row["bj_listed_price_krw"] or row["base_list_price_krw"] or 0)
        band_price = _suggest_band_price(current_price, int(row["band_list_price_krw"] or 0))
        exposure_count = int(row["exposure_count"] or 0)

        ai_score, ai_reason = _score_band_recommendation(
            age_days=age_days,
            exposure_count=exposure_count,
            views=views,
            likes=likes,
            current_price_krw=current_price,
        )

        sku_photos = media_map.get(sku_id, [])
        photos = _build_sku_photo_entries(store_id, sku_id, len(sku_photos))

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
                "category": str(row["category"] or "기타"),
                "current_price_krw": current_price,
                "suggested_band_price_krw": band_price,
                "age_days": age_days,
                "views": views,
                "likes": likes,
                "exposure_count": exposure_count,
                "rotation_status": str(row["rotation_status"] or "ELIGIBLE"),
                "ai_recommend_score": ai_score,
                "ai_reason": ai_reason,
                "reason": ai_reason,
                "thumbnail_url": photos[0]["thumb_url"] if photos else "",
                "photo_count": len(photos),
                "photos": photos,
            }
        )

    if norm_sort == "ai":
        items.sort(
            key=lambda it: (it["ai_recommend_score"], it["age_days"], -it["exposure_count"]),
            reverse=True,
        )
    elif norm_sort == "age":
        items.sort(
            key=lambda it: (it["age_days"], it["ai_recommend_score"]),
            reverse=True,
        )
    elif norm_sort == "price_asc":
        items.sort(key=lambda it: (it["current_price_krw"], -it["age_days"]))
    else:
        items.sort(key=lambda it: (it["current_price_krw"], it["age_days"]), reverse=True)

    sliced = items[:cap]
    return {
        "store_id": store_id,
        "sort_by": norm_sort,
        "captured_at": now.isoformat(),
        "total_count": len(items),
        "returned_count": len(sliced),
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
