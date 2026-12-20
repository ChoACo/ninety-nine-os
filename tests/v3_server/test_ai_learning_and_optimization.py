"""Regression tests for Learning AI, Optimization Lifecycle, Impact & Auto-Markdown."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from nnos.domain.entities import KST
from nnos.intelligence.auto_markdown import (
    get_auto_markdown_policy,
    run_guardrailed_auto_markdown,
    update_auto_markdown_policy,
)
from nnos.intelligence.optimization_advisor import OptimizationAdvisor
from nnos.intelligence.optimization_ai_rewriter import RewriteResult
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.optimization_repo import OptimizationProposalRepository
from nnos.services.optimization_service import OptimizationServiceMixin
from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig


class _FakeOptimizationRuntime(OptimizationServiceMixin):
    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db
        self.pushed_sku_ids: list[str] = []

    def push_bunjang_updates(self, sku_ids: list[str], **_kwargs) -> dict:
        self.pushed_sku_ids.extend(sku_ids)
        return {
            "applied_count": len(sku_ids),
            "failed_count": 0,
            "skipped_count": 0,
            "applied_sku_ids": list(sku_ids),
            "failed": [],
            "skipped_sku_ids": [],
        }


def _seed_sku(
    db: LedgerDatabase,
    sku_id: str,
    *,
    title: str = "폴로 랄프로렌 옥스포드 셔츠",
    brand: str = "POLO",
    price: int = 40_000,
    attrs: dict | None = None,
    registered_days_ago: int = 30,
) -> None:
    now = datetime(2026, 12, 21, 2, 0, 0, tzinfo=KST)
    reg_iso = (now - timedelta(days=registered_days_ago)).isoformat(timespec="seconds")
    now_iso = now.isoformat(timespec="seconds")
    full_attrs = {
        "bunjang_registered_at": reg_iso,
        "bunjang_views": 80,
        "bunjang_likes": 4,
        "market_tier": "MAINSTREAM",
        "garment_season": "ALL_SEASON",
        **(attrs or {}),
    }
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, title, brand, category, size,
                base_list_price_krw, state, attributes_json, sourced_at,
                first_listed_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, '셔츠', 'L', ?, 'LISTED', ?, ?, ?, ?);
            """,
            (
                sku_id,
                sku_id,
                sku_id,
                title,
                brand,
                price,
                json.dumps(full_attrs, ensure_ascii=False),
                reg_iso,
                reg_iso,
                now_iso,
            ),
        )
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, remote_listing_id,
                listing_status, listed_price_krw, published_at, updated_at
            )
            VALUES (?, ?, 'bunjang', ?, 'ACTIVE', ?, ?, ?);
            """,
            (f"lst-{sku_id}", sku_id, f"bj-{sku_id}", price, reg_iso, now_iso),
        )


def _make_test_client(
    tmp_path: Path,
) -> tuple[TestClient, LedgerDatabase, _FakeOptimizationRuntime]:
    store_dir = tmp_path / "ninety_nine"
    store_dir.mkdir()
    db = LedgerDatabase(store_dir / "ledger.sqlite3")
    db.migrate()
    rt = _FakeOptimizationRuntime(db)
    fake_daemon = SimpleNamespace(_runtimes={"ninety_nine": rt})
    settings = ServerSettings(
        env="test",
        dry_run=True,
        auth_token="admin-secret",
        state_dir=tmp_path / "state",
        stores={
            "ninety_nine": StoreConfig(
                store_id="ninety_nine",
                display_name="나인티나인",
                data_dir=store_dir,
                is_damine=False,
            )
        },
    )
    app = create_app(settings, daemon=fake_daemon)
    return TestClient(app), db, rt


def test_ai_recommendations_returns_band_price_and_stale_rotate(tmp_path: Path) -> None:
    client, db, _rt = _make_test_client(tmp_path)
    _seed_sku(db, "SKU-STALE-1", price=45_000, registered_days_ago=40)

    resp = client.get(
        "/api/stores/ninety_nine/ai/recommendations?limit=10",
        headers={"Authorization": "Bearer admin-secret"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1
    item = body["items"][0]
    assert item["band_recommended_price_krw"] is not None
    assert item["band_recommended_price_krw"] >= 5_000
    assert item["listed_days"] >= 39
    assert item["channel_recommendation"] == "BAND_ROTATE"


def test_ai_rewrite_reports_openrouter_used_llm_correctly(tmp_path: Path) -> None:
    client, db, _rt = _make_test_client(tmp_path)
    _seed_sku(db, "SKU-RW-1", price=35_000)
    fake_rw = RewriteResult(
        title="[L] 폴로 랄프로렌 옥스포드 셔츠",
        hashtags=["폴로", "랄프로렌", "셔츠"],
        description="검수 완료 본문",
        engine="openrouter",
        model="google/gemini-2.5-flash",
        summary="AI 리라이팅 완료",
    )
    with patch(
        "nnos.v3_server.routers.pwa.ai_learning.OptimizationAiRewriter.rewrite",
        return_value=fake_rw,
    ):
        resp = client.post(
            "/api/stores/ninety_nine/ai/rewrite",
            headers={"Authorization": "Bearer admin-secret"},
            json={"sku_id": "SKU-RW-1", "platform": "bunjang"},
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["engine"] == "openrouter"
    assert data["used_llm"] is True
    assert data["model"] == "google/gemini-2.5-flash"


def test_optimization_proposals_lifecycle_and_7d_impact(tmp_path: Path) -> None:
    client, db, rt = _make_test_client(tmp_path)
    _seed_sku(db, "SKU-OPT-1", price=40_000, registered_days_ago=35)
    headers = {"Authorization": "Bearer admin-secret"}

    # 1. Diagnose
    r_diag = client.post("/api/stores/ninety_nine/ai/proposals/diagnose", headers=headers)
    assert r_diag.status_code == 200
    assert r_diag.json()["created_count"] >= 1

    # 2. List PENDING
    r_list = client.get("/api/stores/ninety_nine/ai/proposals?status=PENDING", headers=headers)
    assert r_list.status_code == 200
    props = r_list.json()["items"]
    assert len(props) >= 1
    pid = props[0]["proposal_id"]

    # 3. Approve
    r_app = client.post(
        f"/api/stores/ninety_nine/ai/proposals/{pid}/approve",
        headers=headers,
        json={"apply_immediately": False},
    )
    assert r_app.status_code == 200
    assert r_app.json()["ok"] is True

    # 4. Apply approved -> marks APPLIED with baseline
    r_apply = client.post(
        "/api/stores/ninety_nine/ai/proposals/apply",
        headers=headers,
        json={},
    )
    assert r_apply.status_code == 200
    assert r_apply.json()["applied_count"] == 1
    assert "SKU-OPT-1" in rt.pushed_sku_ids

    # 5. Check 7-day Impact endpoint
    r_imp = client.get("/api/stores/ninety_nine/ai/impact", headers=headers)
    assert r_imp.status_code == 200
    imp = r_imp.json()
    assert imp["total_applied"] == 1
    assert imp["items"][0]["views_before"] == 80


def test_guardrailed_auto_markdown_enforces_high_end_off_season_and_daily_cap(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "md.sqlite3")
    db.migrate()
    rt = _FakeOptimizationRuntime(db)
    now_dt = datetime(2026, 12, 21, 10, 0, 0, tzinfo=KST)

    # 1. Eligible MAINSTREAM ALL_SEASON (14d + high views/likes -> PRICE_RESISTANCE)
    _seed_sku(db, "SKU-OK-1", price=40_000, registered_days_ago=14)
    # 2. Excluded HIGH_END
    _seed_sku(
        db,
        "SKU-HIGH-1",
        brand="BURBERRY",
        price=150_000,
        attrs={"market_tier": "HIGH_END", "garment_season": "WINTER"},
        registered_days_ago=14,
    )
    # 3. Excluded OFF_SEASON (SUMMER in December)
    _seed_sku(
        db,
        "SKU-OFF-1",
        price=30_000,
        attrs={"market_tier": "MAINSTREAM", "garment_season": "SUMMER"},
        registered_days_ago=14,
    )

    OptimizationAdvisor(db, now=now_dt).diagnose()
    assert get_auto_markdown_policy(db, now=now_dt)["enabled"] is False
    # Disabled by default -> approves 0
    res_off = run_guardrailed_auto_markdown(db, rt, now=now_dt)
    assert res_off["approved_count"] == 0

    # Enable with daily cap 5 so all 3 proposals are inspected deterministically
    update_auto_markdown_policy(db, {"enabled": True, "max_daily_count": 5}, now=now_dt)
    res_on = run_guardrailed_auto_markdown(db, rt, now=now_dt)
    assert res_on["approved_count"] == 1
    assert res_on["skipped_high_end"] == 1
    assert res_on["skipped_off_season"] == 1

    approved_props = OptimizationProposalRepository(db).list_proposals("APPROVED")
    assert [p.sku_id for p in approved_props] == ["SKU-OK-1"]

    # Lower daily cap to 1 -> already approved 1 today -> daily cap reached
    update_auto_markdown_policy(db, {"enabled": True, "max_daily_count": 1}, now=now_dt)
    res_cap = run_guardrailed_auto_markdown(db, rt, now=now_dt)
    assert res_cap["approved_count"] == 0
    assert res_cap["skipped_reason"] == "daily_cap_reached"


def test_platform_copy_endpoint_returns_all_channels(tmp_path: Path) -> None:
    client, db, _rt = _make_test_client(tmp_path)
    _seed_sku(db, "SKU-COPY-1", price=32_000)
    resp = client.get(
        "/api/stores/ninety_nine/skus/SKU-COPY-1/platform-copy",
        headers={"Authorization": "Bearer admin-secret"},
    )
    assert resp.status_code == 200
    copies = resp.json()["copies"]
    assert set(copies.keys()) == {"BUNJANG", "BAND", "OWN_STORE", "FRUITS"}
    assert copies["BUNJANG"]["price_krw"] == 32_000
