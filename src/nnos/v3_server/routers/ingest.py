"""One-way Main PC GPU Worker -> Server PC ingest endpoint (replaces 2-way SQLite sync)."""

from __future__ import annotations

import hashlib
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
router = APIRouter(prefix="/api/v3/ingest", tags=["ingest"])


class SkuIngestPayload(BaseModel):
    store_id: str = Field(..., pattern="^(ninety_nine|damine)$")
    sku_code: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=300)
    brand: str = Field(default="", max_length=120)
    category: str = Field(default="기타", max_length=120)
    size_label: str = Field(default="Free", max_length=60)
    gender_target: str = Field(default="MEN", pattern="^(MEN|WOMEN|KIDS|UNISEX)$")
    price_krw: int = Field(default=0, ge=0)
    band_price_krw: int = Field(default=0, ge=0)
    sourcing_cost_krw: int | None = Field(default=None, ge=0)
    estimated_weight_kg: float | None = Field(default=None, gt=0.0, le=20.0)
    description: str = Field(default="")
    media_hashes: list[str] = Field(default_factory=list)
    hashtags: list[str] = Field(default_factory=list)
    material: str = Field(default="", max_length=200)
    condition_grade: str = Field(default="", max_length=60)
    condition_notes: str = Field(default="", max_length=500)
    measurements: dict[str, Any] = Field(default_factory=dict)
    platform_copies: dict[str, dict[str, Any]] = Field(default_factory=dict)


def _resolve_ingested_media_path(data_dir: Path | None, sha256_hex: str) -> Path | None:
    if data_dir is None or not sha256_hex:
        return None
    bucket_dir = Path(data_dir) / "media_vault" / "ingest" / sha256_hex[:2]
    if not bucket_dir.is_dir():
        return None
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        cand = bucket_dir / f"{sha256_hex}{ext}"
        if cand.is_file():
            return cand
    return None


def _persist_media_hashes(
    conn: sqlite3.Connection,
    sku_id: str,
    media_hashes: list[str],
    now_iso: str,
    *,
    data_dir: Path | None = None,
) -> None:
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sku_media' LIMIT 1;"
    ).fetchone()
    if has_tbl is None:
        return
    for idx, raw_hash in enumerate(media_hashes):
        h = str(raw_hash or "").strip().lower()
        if not h:
            continue
        existing_file = _resolve_ingested_media_path(data_dir, h)
        resolved_path = str(existing_file) if existing_file is not None else f"ingest://{h}"
        media_id = f"med_{hashlib.sha256(f'{sku_id}:{h}'.encode()).hexdigest()[:16]}"
        conn.execute(
            """
            INSERT OR IGNORE INTO sku_media (
                media_id, sku_id, sort_order, shot_type, media_role,
                original_path, original_sha256, is_primary, storage_tier, created_at
            ) VALUES (?, ?, ?, 'ETC', 'ORIGINAL', ?, ?, ?, 'HOT_SSD', ?);
            """,
            (media_id, sku_id, idx, resolved_path, h, 1 if idx == 0 else 0, now_iso),
        )
        if existing_file is not None:
            conn.execute(
                """
                UPDATE sku_media
                SET original_path = ?
                WHERE sku_id = ? AND original_sha256 = ? AND original_path LIKE 'ingest://%';
                """,
                (str(existing_file), sku_id, h),
            )


def _apply_extended_sku_metadata(
    conn: sqlite3.Connection,
    sku_id: str,
    body: SkuIngestPayload,
) -> None:
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(skus);").fetchall()}
    attrs: dict[str, Any] = {}
    if "attributes_json" in cols:
        row = conn.execute(
            "SELECT attributes_json FROM skus WHERE sku_id = ? LIMIT 1;",
            (sku_id,),
        ).fetchone()
        if row is not None and row[0]:
            try:
                parsed = json.loads(str(row[0]))
                if isinstance(parsed, dict):
                    attrs = parsed
            except Exception:
                attrs = {}

    updates: list[str] = []
    params: list[Any] = []
    if body.material.strip() and "material" in cols:
        updates.append("material = ?")
        params.append(body.material.strip())
    if body.condition_grade.strip() and "condition_grade" in cols:
        updates.append("condition_grade = ?")
        params.append(body.condition_grade.strip())
    if body.condition_notes.strip() and "condition_notes" in cols:
        updates.append("condition_notes = ?")
        params.append(body.condition_notes.strip())
    if body.measurements and "measurements_json" in cols:
        updates.append("measurements_json = ?")
        params.append(json.dumps(body.measurements, ensure_ascii=False))

    resolved_cost: int | None = None
    if body.sourcing_cost_krw is not None:
        resolved_cost = max(0, int(body.sourcing_cost_krw))
    elif body.estimated_weight_kg is not None:
        # Single-supplier fixed 1kg = 5,000 KRW + 10% default discard loss buffer
        raw_cost = max(0.05, float(body.estimated_weight_kg)) * 5_000.0 * 1.10
        resolved_cost = int(((int(raw_cost) + 99) // 100) * 100)
    if resolved_cost is not None and "sourcing_cost_krw" in cols:
        updates.append("sourcing_cost_krw = ?")
        params.append(resolved_cost)

    attrs_dirty = False
    if body.estimated_weight_kg is not None:
        attrs["estimated_weight_kg"] = round(float(body.estimated_weight_kg), 3)
        attrs_dirty = True
    if body.hashtags:
        clean_tags = [str(t).strip().lstrip("#") for t in body.hashtags if str(t).strip()]
        if clean_tags:
            attrs["hashtags"] = clean_tags
            attrs_dirty = True
    if body.platform_copies:
        existing_copies = (
            dict(attrs.get("platform_copies") or {})
            if isinstance(attrs.get("platform_copies"), dict)
            else {}
        )
        existing_copies.update(body.platform_copies)
        attrs["platform_copies"] = existing_copies
        attrs_dirty = True

    if attrs_dirty and "attributes_json" in cols:
        updates.append("attributes_json = ?")
        params.append(json.dumps(attrs, ensure_ascii=False))

    if updates:
        params.append(sku_id)
        conn.execute(f"UPDATE skus SET {', '.join(updates)} WHERE sku_id = ?;", params)


def _upsert_sku(
    conn: sqlite3.Connection,
    body: SkuIngestPayload,
    *,
    data_dir: Path | None = None,
) -> tuple[str, str]:
    now_iso = datetime.now(KST).isoformat(timespec="seconds")
    existing = conn.execute(
        "SELECT sku_id, state FROM skus WHERE sku_code = ? LIMIT 1;",
        (body.sku_code,),
    ).fetchone()
    if existing is not None:
        sku_id = str(existing["sku_id"])
        cur_state = str(existing["state"] or "").upper()
        if cur_state in {"SOLD", "LIQUIDATED"}:
            _persist_media_hashes(conn, sku_id, body.media_hashes, now_iso, data_dir=data_dir)
            return sku_id, "skipped_terminal"
        conn.execute(
            """
            UPDATE skus
            SET title = ?, brand = ?, size = ?, category = ?, gender_target = ?,
                base_list_price_krw = ?, band_list_price_krw = ?, description = ?,
                lock_version = lock_version + 1, updated_at = ?
            WHERE sku_id = ?;
            """,
            (
                body.title,
                body.brand,
                body.size_label,
                body.category,
                body.gender_target,
                body.price_krw,
                body.band_price_krw,
                body.description,
                now_iso,
                sku_id,
            ),
        )
        _apply_extended_sku_metadata(conn, sku_id, body)
        _persist_media_hashes(conn, sku_id, body.media_hashes, now_iso, data_dir=data_dir)
        return sku_id, "updated"

    sku_id = f"sku_{uuid.uuid4().hex[:16]}"
    content_uid = hashlib.sha256(f"{body.store_id}:{body.sku_code}".encode()).hexdigest()[:32]
    conn.execute(
        """
        INSERT INTO skus (
            sku_id, sku_code, content_uid, state, lock_version,
            title, brand, size, category, gender_target,
            description, base_list_price_krw, band_list_price_krw,
            sourced_at, updated_at
        ) VALUES (?, ?, ?, 'ANALYZED', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            sku_id,
            body.sku_code,
            content_uid,
            body.title,
            body.brand,
            body.size_label,
            body.category,
            body.gender_target,
            body.description,
            body.price_krw,
            body.band_price_krw,
            now_iso,
            now_iso,
        ),
    )
    _apply_extended_sku_metadata(conn, sku_id, body)
    _persist_media_hashes(conn, sku_id, body.media_hashes, now_iso, data_dir=data_dir)
    return sku_id, "created"


@router.post("/media", dependencies=[Depends(verify_admin_token)])
async def ingest_media_binary(
    request: Request,
    store_id: str = Query(..., pattern="^(ninety_nine|damine)$"),
    sha256: str = Query(..., min_length=64, max_length=64),
    filename: str = Query(default="photo.jpg", max_length=160),
) -> dict[str, Any]:
    """Receive one-way raw image bytes from Main PC, verify SHA-256, and bind sku_media."""
    norm_hash = sha256.strip().lower()
    if any(c not in "0123456789abcdef" for c in norm_hash):
        raise HTTPException(status_code=400, detail="Invalid sha256 hex digest")

    db_registry = request.app.state.db_registry
    try:
        store_db = db_registry.get(store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    raw_bytes = await request.body()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty media payload")
    actual_hash = hashlib.sha256(raw_bytes).hexdigest().lower()
    if actual_hash != norm_hash:
        raise HTTPException(status_code=400, detail="SHA-256 mismatch on uploaded media")

    ext = Path(filename).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        ext = ".jpg"

    settings = request.app.state.settings
    if settings.dry_run:
        return {"ok": True, "mode": "dry_run", "sha256": norm_hash, "bytes": len(raw_bytes)}

    dest_dir = Path(store_db.store.data_dir) / "media_vault" / "ingest" / norm_hash[:2]
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / f"{norm_hash}{ext}"
    if not dest_path.is_file():
        tmp_path = dest_dir / f".{norm_hash}.{uuid.uuid4().hex[:8]}.tmp"
        tmp_path.write_bytes(raw_bytes)
        os.replace(tmp_path, dest_path)

    def _bind_path(conn: sqlite3.Connection) -> int:
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sku_media' LIMIT 1;"
        ).fetchone()
        if has_tbl is None:
            return 0
        cur = conn.execute(
            """
            UPDATE sku_media
            SET original_path = ?
            WHERE original_sha256 = ? AND original_path LIKE 'ingest://%';
            """,
            (str(dest_path), norm_hash),
        )
        return int(cur.rowcount or 0)

    updated_rows = store_db.run_write(_bind_path)
    return {
        "ok": True,
        "store_id": store_id,
        "sha256": norm_hash,
        "path": str(dest_path),
        "bytes": len(raw_bytes),
        "updated_media_rows": updated_rows,
    }


@router.post("/sku", dependencies=[Depends(verify_admin_token)])
def ingest_sku(body: SkuIngestPayload, request: Request) -> dict[str, Any]:
    """Validate and persist one-way SKU analysis output from Main PC GPU worker."""
    db_registry = request.app.state.db_registry
    try:
        store_db = db_registry.get(body.store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    settings = request.app.state.settings
    event_bus = request.app.state.event_bus

    if settings.dry_run:
        event_bus.publish(
            "sku_ingest_preview",
            body.store_id,
            {"sku_code": body.sku_code, "title": body.title, "dry_run": True},
        )
        return {
            "ok": True,
            "mode": "dry_run",
            "store_id": body.store_id,
            "sku_code": body.sku_code,
            "db_exists": store_db.exists(),
        }

    sku_id, action = store_db.run_write(
        lambda conn: _upsert_sku(conn, body, data_dir=store_db.store.data_dir)
    )
    get_hub_cache().invalidate_store(body.store_id, hard=True)
    event_bus.publish(
        "sku_ingested",
        body.store_id,
        {
            "sku_id": sku_id,
            "sku_code": body.sku_code,
            "action": action,
            "title": body.title,
            "price_krw": body.price_krw,
        },
    )
    event_bus.publish(
        "ledger_changed",
        body.store_id,
        {
            "store_id": body.store_id,
            "action": f"sku_ingested:{action}",
            "sku_id": sku_id,
        },
    )
    return {
        "ok": True,
        "mode": "live",
        "action": action,
        "store_id": body.store_id,
        "sku_id": sku_id,
        "sku_code": body.sku_code,
    }
