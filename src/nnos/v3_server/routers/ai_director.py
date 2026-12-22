"""Lightweight AI Director bridge endpoints for Main PC Heavy AI Co-Processor."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.security import verify_admin_token

KST = timezone(timedelta(hours=9))
router = APIRouter(prefix="/api/v3/ai-director", tags=["ai-director"])

_TERMINAL_STATES = frozenset({"SOLD", "LIQUIDATED"})


class SkuRepairItem(BaseModel):
    """Structured repair payload computed by Main PC AI Engine."""

    sku_id: str = Field(..., min_length=1, max_length=128)
    title: str | None = Field(default=None, min_length=1, max_length=300)
    seo_title: str | None = Field(default=None, max_length=300)
    brand: str | None = Field(default=None, max_length=120)
    category: str | None = Field(default=None, max_length=160)
    size: str | None = Field(default=None, max_length=60)
    gender_target: str | None = Field(default=None, pattern="^(MEN|WOMEN|KIDS|UNISEX)$")
    description: str | None = Field(default=None, max_length=5000)
    base_list_price_krw: int | None = Field(default=None, ge=0)
    band_list_price_krw: int | None = Field(default=None, ge=0)
    material: str | None = Field(default=None, max_length=200)
    condition_grade: str | None = Field(default=None, max_length=60)
    condition_notes: str | None = Field(default=None, max_length=500)
    measurements: dict[str, Any] | None = None
    hashtags: list[str] | None = None
    platform_copies: dict[str, dict[str, Any]] | None = None
    audit_health_score: int | None = Field(default=None, ge=0, le=100)


class BatchRepairRequest(BaseModel):
    """Atomic multi-SKU repair request pushed from Main PC AI Director."""

    items: list[SkuRepairItem] = Field(..., min_length=1, max_length=200)
    mark_bunjang_dirty: bool = True
    actor: str = Field(default="ai_director_main", max_length=64)


class SyncReportRequest(BaseModel):
    """Pre-computed health audit, gap analysis & coach report pushed from Main PC."""

    health_summary: dict[str, Any] = Field(default_factory=dict)
    gap_report: dict[str, Any] = Field(default_factory=dict)
    band_diagnosis: dict[str, Any] = Field(default_factory=dict)
    playbook: dict[str, Any] = Field(default_factory=dict)
    director_status: dict[str, Any] = Field(default_factory=dict)
    synced_by: str = Field(default="os_main", max_length=64)


def _now_iso() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def _safe_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return dict(parsed) if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1;",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table_name});").fetchall()}


def _report_path(request: Request, store_id: str) -> Path:
    state_dir = Path(request.app.state.settings.state_dir)
    return state_dir / "ai_director_reports" / f"{store_id}.json"


@router.get(
    "/stores/{store_id}/audit-feed",
    dependencies=[Depends(verify_admin_token)],
)
def get_audit_feed(
    store_id: str,
    request: Request,
    limit: int = Query(default=500, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    include_sold: bool = Query(default=False),
) -> dict[str, Any]:
    """Return full SKU, channel listing, media, and Band stats for Main PC auditing."""
    db_registry = request.app.state.db_registry
    try:
        store_db = db_registry.get(store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if not store_db.exists():
        raise HTTPException(status_code=503, detail=f"DB unavailable: {store_id}")

    where_sql = "" if include_sold else "WHERE state NOT IN ('SOLD', 'LIQUIDATED')"
    with store_db.read_conn() as conn:
        total_row = conn.execute(f"SELECT COUNT(*) FROM skus {where_sql};").fetchone()
        total = int(total_row[0]) if total_row else 0
        sku_rows = conn.execute(
            f"SELECT * FROM skus {where_sql} ORDER BY updated_at DESC LIMIT ? OFFSET ?;",
            (limit, offset),
        ).fetchall()

        sku_ids = [str(r["sku_id"]) for r in sku_rows]
        listings_by_sku: dict[str, list[dict[str, Any]]] = {}
        media_by_sku: dict[str, list[dict[str, Any]]] = {}

        if sku_ids:
            has_listings = _table_exists(conn, "channel_listings")
            has_media = _table_exists(conn, "sku_media")
            chunk_size = 200
            for start in range(0, len(sku_ids), chunk_size):
                chunk = sku_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                if has_listings:
                    for lrow in conn.execute(
                        f"SELECT * FROM channel_listings WHERE sku_id IN ({placeholders});",
                        chunk,
                    ).fetchall():
                        d = dict(lrow)
                        listings_by_sku.setdefault(str(d["sku_id"]), []).append(d)
                if has_media:
                    for mrow in conn.execute(
                        f"""
                        SELECT media_id, sku_id, sort_order, shot_type, media_role,
                               original_sha256, is_primary
                        FROM sku_media
                        WHERE sku_id IN ({placeholders})
                        ORDER BY sort_order ASC;
                        """,
                        chunk,
                    ).fetchall():
                        d = dict(mrow)
                        media_by_sku.setdefault(str(d["sku_id"]), []).append(d)

        band_stats: dict[str, Any] = {}
        if _table_exists(conn, "band_ledger_posts"):
            brow = conn.execute(
                """
                SELECT COUNT(*) AS total_posts,
                       SUM(CASE WHEN comment_count = 0 THEN 1 ELSE 0 END) AS zero_comment_posts,
                       SUM(CASE WHEN post_status = 'SOLD' THEN 1 ELSE 0 END) AS sold_posts,
                       AVG(comment_count) AS avg_comments
                FROM band_ledger_posts;
                """
            ).fetchone()
            if brow is not None:
                band_stats = {
                    "total_posts": int(brow["total_posts"] or 0),
                    "zero_comment_posts": int(brow["zero_comment_posts"] or 0),
                    "sold_posts": int(brow["sold_posts"] or 0),
                    "avg_comments": round(float(brow["avg_comments"] or 0.0), 2),
                }

    items: list[dict[str, Any]] = []
    for row in sku_rows:
        rec = dict(row)
        sid = str(rec["sku_id"])
        attrs = _safe_json_dict(rec.get("attributes_json"))
        meas = _safe_json_dict(rec.get("measurements_json"))
        rec["attributes"] = attrs
        rec["measurements"] = meas
        rec["hashtags"] = list(attrs.get("hashtags") or [])
        rec["platform_copies"] = (
            dict(attrs.get("platform_copies") or {})
            if isinstance(attrs.get("platform_copies"), dict)
            else {}
        )
        rec["listings"] = listings_by_sku.get(sid, [])
        rec["media"] = media_by_sku.get(sid, [])
        items.append(rec)

    return {
        "ok": True,
        "store_id": store_id,
        "total": total,
        "limit": limit,
        "offset": offset,
        "band_stats": band_stats,
        "items": items,
    }


@router.post(
    "/stores/{store_id}/batch-repair",
    dependencies=[Depends(verify_admin_token)],
)
def batch_repair_skus(
    store_id: str,
    body: BatchRepairRequest,
    request: Request,
) -> dict[str, Any]:
    """Atomically apply Main PC AI repairs to SKUs and mark Bunjang dirty flags."""
    db_registry = request.app.state.db_registry
    try:
        store_db = db_registry.get(store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if not store_db.exists():
        raise HTTPException(status_code=503, detail=f"DB unavailable: {store_id}")

    now_iso = _now_iso()

    def _apply(conn: sqlite3.Connection) -> dict[str, Any]:
        cols = _table_columns(conn, "skus")
        has_events = _table_exists(conn, "sku_events")
        updated_ids: list[str] = []
        skipped: list[dict[str, str]] = []

        for item in body.items:
            row = conn.execute(
                "SELECT * FROM skus WHERE sku_id = ? LIMIT 1;",
                (item.sku_id,),
            ).fetchone()
            if row is None:
                skipped.append({"sku_id": item.sku_id, "reason": "not_found"})
                continue
            cur = dict(row)
            cur_state = str(cur.get("state") or "").upper()
            if cur_state in _TERMINAL_STATES:
                skipped.append({"sku_id": item.sku_id, "reason": f"terminal:{cur_state}"})
                continue

            attrs = _safe_json_dict(cur.get("attributes_json"))
            set_clauses: list[str] = []
            params: list[Any] = []
            changed: dict[str, Any] = {}
            dirty_fields = list(attrs.get("bunjang_dirty_fields") or [])

            direct_map: list[tuple[str, str, Any, str | None]] = [
                ("title", "title", item.title.strip() if item.title is not None else None, "title"),
                (
                    "seo_title",
                    "seo_title",
                    item.seo_title.strip() if item.seo_title is not None else None,
                    None,
                ),
                ("brand", "brand", item.brand.strip() if item.brand is not None else None, "brand"),
                (
                    "category",
                    "category",
                    item.category.strip() if item.category is not None else None,
                    "category",
                ),
                ("size", "size", item.size.strip() if item.size is not None else None, "size"),
                ("gender_target", "gender_target", item.gender_target, None),
                (
                    "description",
                    "description",
                    item.description.strip() if item.description is not None else None,
                    "description",
                ),
                ("base_list_price_krw", "base_list_price_krw", item.base_list_price_krw, "price"),
                ("band_list_price_krw", "band_list_price_krw", item.band_list_price_krw, None),
                (
                    "material",
                    "material",
                    item.material.strip() if item.material is not None else None,
                    None,
                ),
                (
                    "condition_grade",
                    "condition_grade",
                    item.condition_grade.strip() if item.condition_grade is not None else None,
                    None,
                ),
                (
                    "condition_notes",
                    "condition_notes",
                    item.condition_notes.strip() if item.condition_notes is not None else None,
                    None,
                ),
            ]
            for col_name, key_name, new_val, dirty_key in direct_map:
                if new_val is None or col_name not in cols:
                    continue
                if cur.get(col_name) != new_val:
                    set_clauses.append(f"{col_name} = ?")
                    params.append(new_val)
                    changed[key_name] = {"from": cur.get(col_name), "to": new_val}
                    if dirty_key and dirty_key not in dirty_fields:
                        dirty_fields.append(dirty_key)

            if item.measurements is not None and "measurements_json" in cols:
                meas_str = json.dumps(item.measurements, ensure_ascii=False)
                if cur.get("measurements_json") != meas_str:
                    set_clauses.append("measurements_json = ?")
                    params.append(meas_str)
                    changed["measurements"] = item.measurements

            attrs_changed = False
            if item.hashtags is not None:
                clean_tags = [str(t).strip().lstrip("#") for t in item.hashtags if str(t).strip()]
                if attrs.get("hashtags") != clean_tags:
                    attrs["hashtags"] = clean_tags
                    attrs_changed = True
                    changed["hashtags"] = clean_tags
                    if "tags" not in dirty_fields:
                        dirty_fields.append("tags")

            if item.platform_copies is not None:
                existing_copies = (
                    dict(attrs.get("platform_copies") or {})
                    if isinstance(attrs.get("platform_copies"), dict)
                    else {}
                )
                existing_copies.update(item.platform_copies)
                attrs["platform_copies"] = existing_copies
                attrs_changed = True
                changed["platform_copies"] = sorted(item.platform_copies.keys())

            if item.audit_health_score is not None:
                attrs["ai_health_score"] = int(item.audit_health_score)
                attrs["ai_repaired_at"] = now_iso
                attrs_changed = True

            if body.mark_bunjang_dirty and dirty_fields:
                attrs["bunjang_sync_dirty"] = True
                attrs["bunjang_dirty_fields"] = dirty_fields
                attrs_changed = True

            if not set_clauses and not attrs_changed:
                skipped.append({"sku_id": item.sku_id, "reason": "no_changes"})
                continue

            if "attributes_json" in cols:
                set_clauses.append("attributes_json = ?")
                params.append(json.dumps(attrs, ensure_ascii=False))
            if "lock_version" in cols:
                set_clauses.append("lock_version = lock_version + 1")
            if "updated_at" in cols:
                set_clauses.append("updated_at = ?")
                params.append(now_iso)

            params.append(item.sku_id)
            conn.execute(
                f"UPDATE skus SET {', '.join(set_clauses)} WHERE sku_id = ?;",
                params,
            )
            if has_events:
                conn.execute(
                    """
                    INSERT INTO sku_events (
                        event_id, sku_id, from_state, to_state,
                        event_type, actor, correlation_id, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, 'AI_DIRECTOR_REPAIRED', ?, ?, ?, ?);
                    """,
                    (
                        f"evt_{uuid.uuid4().hex[:16]}",
                        item.sku_id,
                        cur_state,
                        cur_state,
                        body.actor,
                        f"repair_{uuid.uuid4().hex[:12]}",
                        json.dumps({"changed": changed}, ensure_ascii=False),
                        now_iso,
                    ),
                )
            updated_ids.append(item.sku_id)

        return {
            "ok": True,
            "store_id": store_id,
            "updated_count": len(updated_ids),
            "updated_sku_ids": updated_ids,
            "skipped": skipped,
        }

    result = store_db.run_write(_apply)
    if result["updated_count"] > 0:
        get_hub_cache().invalidate_store(store_id, hard=True)
        event_bus = getattr(request.app.state, "event_bus", None)
        if event_bus is not None:
            event_bus.publish(
                "ledger_changed",
                store_id,
                {
                    "store_id": store_id,
                    "action": "ai_director_batch_repair",
                    "updated_count": result["updated_count"],
                },
            )
            event_bus.publish(
                "optimization_updated",
                store_id,
                {
                    "store_id": store_id,
                    "action": "batch_repair",
                    "updated_sku_ids": result["updated_sku_ids"][:20],
                },
            )
    return result


@router.post(
    "/stores/{store_id}/sync-report",
    dependencies=[Depends(verify_admin_token)],
)
def sync_director_report(
    store_id: str,
    body: SyncReportRequest,
    request: Request,
) -> dict[str, Any]:
    """Persist lightweight pre-computed Main PC AI Coach & Audit report for /admin web."""
    if store_id not in request.app.state.settings.stores:
        raise HTTPException(status_code=404, detail=f"Unknown store_id: {store_id}")
    target = _report_path(request, store_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "store_id": store_id,
        "synced_at": _now_iso(),
        "synced_by": body.synced_by,
        "health_summary": body.health_summary,
        "gap_report": body.gap_report,
        "band_diagnosis": body.band_diagnosis,
        "playbook": body.playbook,
        "director_status": body.director_status,
    }
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return {"ok": True, "store_id": store_id, "synced_at": payload["synced_at"]}


@router.get(
    "/stores/{store_id}/latest-report",
    dependencies=[Depends(verify_admin_token)],
)
def get_latest_director_report(store_id: str, request: Request) -> dict[str, Any]:
    """Return latest Main PC synced AI Coach & Health Audit report in 0ms."""
    if store_id not in request.app.state.settings.stores:
        raise HTTPException(status_code=404, detail=f"Unknown store_id: {store_id}")
    target = _report_path(request, store_id)
    if not target.is_file():
        return {
            "ok": True,
            "store_id": store_id,
            "has_report": False,
            "synced_at": "",
            "health_summary": {},
            "gap_report": {},
            "band_diagnosis": {},
            "playbook": {},
            "director_status": {},
        }
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Corrupt report cache: {exc}") from exc
    return {"ok": True, "has_report": True, **dict(data)}
