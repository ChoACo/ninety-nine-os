"""Direct Single-Writer SQLite ledger read endpoints for Main PC & WebApp."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server.security import require_store_access, verify_any_token

router = APIRouter(prefix="/api/v3/stores/{store_id}", tags=["ledger"])


@router.get("/skus")
def list_skus(
    store_id: str,
    request: Request,
    q: str = Query(default="", max_length=100),
    state: str = Query(default="", max_length=32),
    limit: int = Query(default=30, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_store_access(store_id, principal)
    db_registry = request.app.state.db_registry
    try:
        store_db = db_registry.get(store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if not store_db.exists():
        raise HTTPException(status_code=503, detail=f"DB unavailable: {store_id}")

    where_clauses: list[str] = []
    params: list[Any] = []
    if q.strip():
        like = f"%{q.strip()}%"
        where_clauses.append("(sku_code LIKE ? OR title LIKE ? OR brand LIKE ?)")
        params.extend([like, like, like])
    if state.strip():
        where_clauses.append("state = ?")
        params.append(state.strip().upper())

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    with store_db.read_conn() as conn:
        total_row = conn.execute(
            f"SELECT COUNT(*) FROM skus {where_sql};",
            params,
        ).fetchone()
        total = int(total_row[0]) if total_row else 0

        rows = conn.execute(
            f"""
            SELECT sku_id, sku_code, state, title, brand, size, category,
                   base_list_price_krw, band_list_price_krw, final_sold_price,
                   sold_channel, updated_at
            FROM skus
            {where_sql}
            ORDER BY updated_at DESC
            LIMIT ? OFFSET ?;
            """,
            [*params, limit, offset],
        ).fetchall()

    return {
        "ok": True,
        "store_id": store_id,
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [dict(r) for r in rows],
    }


@router.get("/skus/{sku_code}")
def get_sku_detail(
    store_id: str,
    sku_code: str,
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_store_access(store_id, principal)
    db_registry = request.app.state.db_registry
    try:
        store_db = db_registry.get(store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    with store_db.read_conn() as conn:
        row = conn.execute(
            "SELECT * FROM skus WHERE sku_code = ? OR sku_id = ? LIMIT 1;",
            (sku_code, sku_code),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"SKU not found: {sku_code}")
        sku = dict(row)
        sku_id = sku["sku_id"]

        existing = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
        }
        listings = (
            [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM channel_listings WHERE sku_id = ?;",
                    (sku_id,),
                ).fetchall()
            ]
            if "channel_listings" in existing
            else []
        )
        media = (
            [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM sku_media WHERE sku_id = ?;",
                    (sku_id,),
                ).fetchall()
            ]
            if "sku_media" in existing
            else []
        )

    return {
        "ok": True,
        "store_id": store_id,
        "sku": sku,
        "listings": listings,
        "media": media,
    }
