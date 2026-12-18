"""Comprehensive verification tests for Components 1-5 of V3 overhaul."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from nnos.domain.damine_lockout import damine_band_lockout_reason
from nnos.domain.entities import KST, Sku
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.domain.metadata_repair import _extract_brand, _extract_size
from nnos.intelligence.band_market_parser import _size_candidates
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.mobile_pickup_repo import (
    list_sold_pickup_items,
    record_pickup_cancellation_on_conn,
)
from nnos.ledger.mobile_rotation_repo import (
    _suggest_band_price,
    list_bunjang_rotation_candidates,
    update_skus_band_start_price,
)
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.orchestrator.clockwork_engine import (
    DEFAULT_CLOCKWORK_GEARS,
    AutonomousClockworkEngine,
)
from nnos.services.band_ledger_service import BandLedgerServiceMixin
from nnos.services.cashflow_models import compute_band_ai_price_with_rationale
from nnos.v3_server.daemon_bridge import DaemonBridge
from nnos.v3_server.routers.health import router as health_router
from nnos.v3_server.routers.pwa.ai_learning import router as ai_learning_router
from nnos.v3_server.security import verify_admin_token


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    return db


def _seed_sku(
    skus: SkuRepository,
    *,
    sku_id: str,
    title: str,
    brand: str = "POLO",
    size: str = "L",
    category: str = "셔츠",
    base_price: int = 25_000,
    band_price: int | None = None,
    state: SkuState = SkuState.LISTED,
) -> Sku:
    return skus.create_sku(
        sku_id=sku_id,
        sku_code=f"NN-{sku_id[-4:]}",
        content_uid=f"uid-{sku_id}",
        state=state,
        title=title,
        brand=brand,
        size=size,
        category=category,
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=base_price,
        band_list_price_krw=band_price or 0,
    )


def test_component1_lockout_and_bridge_terminal_status() -> None:
    bridge = DaemonBridge(SimpleNamespace(), SimpleNamespace())
    res = bridge._wait_for_job_completion(
        {"status": "RUNNING"},
        lambda _sid: {"status": "SKIPPED_LOCKOUT"},
        "damine",
        timeout_sec=0.5,
    )
    assert res["status"] == "SKIPPED_LOCKOUT"

    reason_21 = damine_band_lockout_reason(
        datetime(2026, 12, 18, 21, 1, 0, tzinfo=KST),
        completed_dates={},
    )
    assert reason_21 is not None and "21:01:30" in reason_21
    reason_22 = damine_band_lockout_reason(
        datetime(2026, 12, 18, 22, 1, 0, tzinfo=KST),
        completed_dates={},
    )
    assert reason_22 is not None and "22:01:30" in reason_22


def test_component2_parsing_notices_and_pickup_1to1_sync(tmp_path: Path) -> None:
    brand = _extract_brand("닥스 체크 폴로 카라티 [W30 L34]", "", "")
    size = _extract_size("닥스 체크 폴로 카라티 [W30 L34]", "")
    assert brand == "닥스"
    assert size == "W30 L34"
    assert _size_candidates("[W30 L34]")[0] == "30"

    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    band_repo = BandLedgerRepository(db)

    band_repo.upsert_posts(
        [
            BandLedgerPost(
                post_uid="uid-notice-1",
                band_pid="notice-1",
                account_id="default",
                post_url="https://band.us/band/1/post/notice-1",
                title="잠시뒤 21시 업뎃합니다",
            )
        ]
    )
    notice = band_repo.get_post("notice-1")
    assert notice is not None and notice.post_status == "NOTICE"

    sku = _seed_sku(skus, sku_id="sku-pickup-1", title="랄프로렌 옥스포드 셔츠")
    listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="bj-pickup-1",
        listed_price_krw=25_000,
        listing_status=ListingStatus.DELISTED,
    )
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                post_uid="uid-band-p1",
                band_pid="band-p1",
                account_id="default",
                post_url="https://band.us/band/1/post/band-p1",
                title="랄프로렌 옥스포드 셔츠",
                list_price_krw=5_000,
                sold_price_krw=5_000,
                post_status="SOLD",
                buyer_name="홍길동",
            )
        ]
    )
    band_repo.upsert_cross_link(
        sku_id=sku.sku_id,
        channel_code="band",
        remote_pid="band-p1",
        account_id="default",
        remote_url="https://band.us/band/1/post/band-p1",
        match_status="CONFIRMED",
        confidence=1.0,
    )

    pickup_res = list_sold_pickup_items(db, store_id="ninety_nine")
    assert pickup_res["items"]
    item = pickup_res["items"][0]
    assert item["bunjang_pid"] == "bj-pickup-1"
    assert item["bunjang_hidden"] is True
    assert item["link_verified"] is True

    with db.write_transaction() as conn:
        record_pickup_cancellation_on_conn(
            conn,
            channel_code="band",
            item_key="band-p1",
            sku_id=sku.sku_id,
            reason="단순변심",
            cancelled_at="2026-12-18T13:00:00+09:00",
        )
    post_after = band_repo.get_post("band-p1")
    assert post_after is not None and post_after.post_status == "CANCELLED"


def test_component3_and_4_band_pricing_override_and_reserved_ledger(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)

    low_sku = _seed_sku(
        skus,
        sku_id="sku-low-1",
        title="유니클로 면 셔츠",
        base_price=25_000,
        band_price=15_000,
    )
    price_low, _ = compute_band_ai_price_with_rationale(
        low_sku,
        current_price=25_000,
        exposure_count=1,
        prev_band_price_krw=15_000,
    )
    assert price_low == 5_000

    high_sku = _seed_sku(
        skus,
        sku_id="sku-high-1",
        title="버버리 트렌치 코트",
        category="코트",
        base_price=60_000,
        band_price=25_000,
    )
    price_high, _ = compute_band_ai_price_with_rationale(
        high_sku,
        current_price=60_000,
        age_days=20,
        exposure_count=1,
        prev_band_price_krw=25_000,
    )
    assert 10_000 <= price_high <= 23_000

    # Manual override applies once when flag is set, and clears on reset
    updated = update_skus_band_start_price(db, [low_sku.sku_id], 12_000)
    assert updated == 1
    reloaded = skus.get_sku(low_sku.sku_id)
    assert reloaded is not None
    assert reloaded.attributes.get("band_price_manual_override") is True
    manual_price, manual_reason = _suggest_band_price(
        25_000,
        12_000,
        base_list_price_krw=25_000,
        sku=reloaded,
        manual_override=True,
    )
    assert manual_price == 12_000 and "수동 시작가" in manual_reason

    update_skus_band_start_price(db, [low_sku.sku_id], 0)
    reset_sku = skus.get_sku(low_sku.sku_id)
    assert reset_sku is not None
    assert "band_price_manual_override" not in reset_sku.attributes

    # Reserved ledger in rotation payload
    listings.create_listing(
        sku_id=high_sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=18_000,
        listing_status=ListingStatus.RESERVED,
        channel_payload={"scheduled_for_kst": "2026-12-19T10:00:00+09:00"},
    )
    rot = list_bunjang_rotation_candidates(db, store_id="ninety_nine")
    assert rot["reserved_summary"]["count"] == 1
    assert rot["reserved_summary"]["price_sum_krw"] == 18_000
    assert rot["reserved_ledger"][0]["sku_id"] == high_sku.sku_id


def test_component5_sale_outcomes_clockwork_and_ai_routes(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    sku = _seed_sku(skus, sku_id="sku-ai-1", title="폴로 랄프로렌 니트", base_price=35_000)

    class _FakeService(BandLedgerServiceMixin):
        def __init__(self, db_inst: LedgerDatabase) -> None:
            self.db = db_inst

        def _now(self) -> datetime:
            return datetime(2026, 12, 18, 15, 0, tzinfo=KST)

        def set_bunjang_hidden_batch(
            self, sku_ids: list[str], *, hidden: bool = True
        ) -> dict[str, Any]:
            del hidden
            return {"changed_sku_ids": list(sku_ids), "failed": []}

    svc = _FakeService(db)
    svc.confirm_band_sold_match_candidates(
        [
            SimpleNamespace(
                sku_id=sku.sku_id,
                account_id="default",
                post_url="https://band.us/band/1/post/999",
                sold_price_krw=12_000,
            )
        ]
    )
    outcome = SaleOutcomeRepository(db).get_for_sku(sku.sku_id)
    assert outcome is not None
    assert outcome.channel_code == "BAND"
    assert outcome.final_sold_price_krw == 12_000

    assert any(g.gear_id == "ai_optimization_diagnose" for g in DEFAULT_CLOCKWORK_GEARS)
    engine = AutonomousClockworkEngine(
        db=db,
        store_profile_id="ninety_nine",
        runtime=SimpleNamespace(),
    )
    status, summary, _ = engine._dispatch_gear("ai_optimization_diagnose")
    assert status in {"OK", "NOOP"}
    assert "AI" in summary

    # Active SKU for recommendations & rewrite routes
    active_sku = _seed_sku(
        skus,
        sku_id="sku-ai-2",
        title="나이키 윈드러너 자켓",
        brand="NIKE",
        base_price=42_000,
    )
    daemon = SimpleNamespace(
        _runtimes={"ninety_nine": SimpleNamespace(db=db)},
        auth_tokens=None,
    )
    app = FastAPI()
    app.include_router(health_router)
    app.include_router(ai_learning_router)
    app.state.settings = SimpleNamespace(env="test", dry_run=False, stores={"ninety_nine": {}})
    app.state.daemon_bridge = SimpleNamespace(is_attached=True, daemon=daemon)
    app.state.event_bus = SimpleNamespace(subscriber_count=0)
    app.state.job_queue = SimpleNamespace(snapshot=lambda: {})
    app.dependency_overrides[verify_admin_token] = lambda: None
    client = TestClient(app)

    r_health = client.get("/health")
    assert r_health.status_code == 200

    r_status = client.get("/api/stores/ninety_nine/ai/learning-status")
    assert r_status.status_code == 200
    assert r_status.json()["counts"]["sale_outcomes"] >= 1

    r_rec = client.get("/api/stores/ninety_nine/ai/recommendations")
    assert r_rec.status_code == 200
    assert any(it["sku_id"] == active_sku.sku_id for it in r_rec.json()["items"])

    r_rw = client.post(
        "/api/stores/ninety_nine/ai/rewrite",
        json={"sku_id": active_sku.sku_id, "platform": "band"},
    )
    assert r_rw.status_code == 200
    assert r_rw.json()["band_caption"] is not None
