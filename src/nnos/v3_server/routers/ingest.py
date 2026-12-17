"""One-way Main PC GPU Worker -> Server PC ingest endpoint (replaces 2-way SQLite sync)."""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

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
    description: str = Field(default="")
    media_hashes: list[str] = Field(default_factory=list)


def _persist_media_hashes(
    conn: sqlite3.Connection,
    sku_id: str,
    media_hashes: list[str],
    now_iso: str,
) -> None:
    for idx, raw_hash in enumerate(media_hashes):
        h = str(raw_hash or "").strip()
        if not h:
            continue
        media_id = f"med_{hashlib.sha256(f'{sku_id}:{h}'.encode()).hexdigest()[:16]}"
        conn.execute(
            """
            INSERT OR IGNORE INTO sku_media (
                media_id, sku_id, sort_order, shot_type, media_role,
                original_path, original_sha256, is_primary, storage_tier, created_at
            ) VALUES (?, ?, ?, 'ETC', 'ORIGINAL', ?, ?, ?, 'HOT_SSD', ?);
            """,
            (media_id, sku_id, idx, f"ingest://{h}", h, 1 if idx == 0 else 0, now_iso),
        )


def _upsert_sku(conn: sqlite3.Connection, body: SkuIngestPayload) -> tuple[str, str]:
    now_iso = datetime.now(KST).isoformat(timespec="seconds")
    existing = conn.execute(
        "SELECT sku_id FROM skus WHERE sku_code = ? LIMIT 1;",
        (body.sku_code,),
    ).fetchone()
    if existing is not None:
        sku_id = str(existing["sku_id"])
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
        _persist_media_hashes(conn, sku_id, body.media_hashes, now_iso)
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
    _persist_media_hashes(conn, sku_id, body.media_hashes, now_iso)
    return sku_id, "created"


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

    sku_id, action = store_db.run_write(lambda conn: _upsert_sku(conn, body))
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
    return {
        "ok": True,
        "mode": "live",
        "action": action,
        "store_id": body.store_id,
        "sku_id": sku_id,
        "sku_code": body.sku_code,
    }
