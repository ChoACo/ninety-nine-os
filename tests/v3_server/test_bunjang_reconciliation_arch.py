"""Architecture and regression tests for Bunjang Reconciliation & Management."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from nnos.domain.entities import kst_now
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.ledger.bunjang_head import mark_remote_absent_listings
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mobile_rotation_repo import list_bunjang_rotation_candidates

REPO_ROOT = Path(__file__).resolve().parents[2]
KST = timezone(timedelta(hours=9))


def _seed_bunjang_sku(
    db: LedgerDatabase,
    sku_id: str,
    *,
    state: str = "LISTED",
    title: str = "원장 상품명",
    price: int = 30_000,
    listing_status: str = "ACTIVE",
    remote_id: str = "999001",
    attrs: dict | None = None,
    payload: dict | None = None,
) -> None:
    ts = kst_now().isoformat()
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, state, title, brand, size, category,
                gender_target, base_list_price_krw, band_list_price_krw,
                attributes_json, sourced_at, first_listed_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'POLO', 'L', '자켓', 'MEN', ?, 0, ?, ?, ?, ?);
            """,
            (
                sku_id,
                sku_id.upper(),
                sku_id,
                state,
                title,
                price,
                json.dumps(attrs or {}, ensure_ascii=False),
                ts,
                ts,
                ts,
            ),
        )
        if remote_id:
            conn.execute(
                """
                INSERT INTO channel_listings (
                    listing_id, sku_id, channel_code, account_id, remote_listing_id,
                    listed_price_krw, listing_status, channel_payload_json, updated_at
                ) VALUES (?, ?, 'bunjang', 'default', ?, ?, ?, ?, ?);
                """,
                (
                    f"lst_{sku_id}",
                    sku_id,
                    remote_id,
                    price,
                    listing_status,
                    json.dumps(payload or {}, ensure_ascii=False),
                    ts,
                ),
            )


def test_mark_remote_absent_catches_active_ghost_listings_and_fails_closed(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "bj_absent.db")
    _seed_bunjang_sku(db, "sku_live", remote_id="1001", listing_status="ACTIVE")
    _seed_bunjang_sku(db, "sku_ghost", remote_id="1002", listing_status="ACTIVE")

    # Empty live_remote_pids must do nothing (Fail-Closed guard)
    with db.write_transaction() as conn:
        res_empty = mark_remote_absent_listings(
            conn, account_id="default", live_remote_pids=[]
        )
    assert res_empty["archived_count"] == 0

    # Complete scan containing 1001 only -> 1002 ACTIVE becomes RECONCILE_REQUIRED + absent
    with db.write_transaction() as conn:
        res = mark_remote_absent_listings(
            conn, account_id="default", live_remote_pids=["1001"]
        )
    assert res["archived_count"] == 1

    with db.read_connection() as conn:
        row_live = conn.execute(
            "SELECT listing_status FROM channel_listings WHERE sku_id = 'sku_live'"
        ).fetchone()
        row_ghost = conn.execute(
            "SELECT listing_status, error_detail, channel_payload_json "
            "FROM channel_listings WHERE sku_id = 'sku_ghost'"
        ).fetchone()
        sku_ghost = conn.execute(
            "SELECT attributes_json FROM skus WHERE sku_id = 'sku_ghost'"
        ).fetchone()

    assert row_live["listing_status"] == "ACTIVE"
    assert row_ghost["listing_status"] == "RECONCILE_REQUIRED"
    assert row_ghost["error_detail"] == "REMOTE_ABSENT_ARCHIVED"
    assert json.loads(row_ghost["channel_payload_json"])["bunjang_remote_absent"] is True
    assert json.loads(sku_ghost["attributes_json"])["bunjang_remote_absent"] is True


def test_reconcile_from_remote_and_archive_absent_with_audit_events(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "bj_reconcile.db")
    _seed_bunjang_sku(
        db,
        "sku_drift",
        title="구 원장명",
        price=25_000,
        remote_id="2001",
        attrs={
            "bunjang_remote_title": "실제 번장명",
            "bunjang_remote_price_krw": 22_000,
            "bunjang_sync_dirty": False,
        },
    )
    _seed_bunjang_sku(
        db,
        "sku_dirty",
        title="어드민 수정명",
        price=29_000,
        remote_id="2002",
        attrs={
            "bunjang_remote_title": "실제 번장명",
            "bunjang_remote_price_krw": 22_000,
            "bunjang_sync_dirty": True,
        },
    )
    _seed_bunjang_sku(
        db,
        "sku_absent",
        title="유령 상품",
        price=15_000,
        remote_id="2003",
        attrs={"bunjang_remote_absent": True},
    )

    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.Lock()
    daemon._runtimes = {"ninety_nine": SimpleNamespace(db=db)}
    emitted: list[tuple[str, str]] = []
    daemon.emit_store_mutation = lambda sid, evt, **_kw: emitted.append((sid, evt))

    rec = daemon.reconcile_bunjang_from_remote("ninety_nine")
    assert rec["updated_count"] == 1

    arch = daemon.archive_absent_or_pending_skus("ninety_nine", include_pending=False)
    assert arch["archived_count"] == 1

    with db.read_connection() as conn:
        s_drift = conn.execute(
            "SELECT title, base_list_price_krw FROM skus WHERE sku_id = 'sku_drift'"
        ).fetchone()
        s_dirty = conn.execute(
            "SELECT title, base_list_price_krw FROM skus WHERE sku_id = 'sku_dirty'"
        ).fetchone()
        s_absent = conn.execute(
            "SELECT state FROM skus WHERE sku_id = 'sku_absent'"
        ).fetchone()
        ev_types = [
            r["event_type"]
            for r in conn.execute("SELECT event_type FROM sku_events").fetchall()
        ]

    assert s_drift["title"] == "실제 번장명"
    assert s_drift["base_list_price_krw"] == 22_000
    assert s_dirty["title"] == "어드민 수정명"
    assert s_dirty["base_list_price_krw"] == 29_000
    assert s_absent["state"] == "LIQUIDATED"
    assert "SKU_EDITED" in ev_types
    assert "SKU_LIQUIDATED" in ev_types


def test_rotation_excludes_remote_absent_bunjang_listing(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "bj_rot.db")
    _seed_bunjang_sku(
        db,
        "sku_ghost_rot",
        remote_id="3001",
        listing_status="ACTIVE",
        payload={"bunjang_remote_absent": True},
    )
    res = list_bunjang_rotation_candidates(
        db,
        store_id="ninety_nine",
        include_unlisted=False,
        include_photos=False,
        captured_at=datetime(2026, 12, 21, 1, 0, tzinfo=KST),
    )
    assert res["returned_count"] == 0


def test_inventory_js_has_bunjang_reconciliation_controls() -> None:
    js = (REPO_ROOT / "src/nnos/hub/web/admin/tabs/inventory.js").read_text(encoding="utf-8")
    assert "invPushDirtyBtn" in js
    assert "invReconcileDriftBtn" in js
    assert "invArchiveAbsentBtn" in js
    assert "data-issuefilter" in js
    assert "/bunjang/reconcile-from-remote" in js
    assert "/bunjang/archive-absent" in js
