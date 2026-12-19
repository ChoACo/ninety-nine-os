"""Regression tests for Band publish fixes, N:1 cross-linking, weight cost, janitor, & API speed."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from nnos.channels.band.post_content import (
    clean_band_title,
    strip_category_breadcrumbs_from_title,
)
from nnos.channels.band.shell_band.band_jobs import KST, BandJob
from nnos.channels.band.shell_band.band_publisher import _ensure_future_10min_schedule
from nnos.domain.entities import Sku
from nnos.domain.enums import ChannelCode, GenderTarget, SkuState
from nnos.hub.storage_janitor import HubStorageJanitor
from nnos.intelligence.channel_cross_linker import ChannelCrossLinker
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mission_control_repo import MissionControlReadRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.cashflow_models import CashflowPolicy
from nnos.services.cashflow_service import CashflowService
from nnos.v3_server.routers.pwa._helpers import serve_media
from nnos.v3_server.routers.pwa.mission_control import pwa_clockwork_run


def test_strip_category_breadcrumbs_from_title() -> None:
    assert (
        strip_category_breadcrumbs_from_title("상의 > 반팔 티셔츠 [M] 나이키 조던 반팔 티셔츠 상의")
        == "[M] 나이키 조던 반팔 티셔츠"
    )
    assert (
        strip_category_breadcrumbs_from_title("[XXL] Jeep 지프 로고 맨투맨 맨투맨/스웨트셔츠")
        == "[XXL] Jeep 지프 로고 맨투맨"
    )
    assert (
        clean_band_title("[XL] 폴햄 카라 반팔 폴로티셔츠 남성 의류 상의 폴로티셔츠", {})
        == "[XL] 폴햄 카라 반팔 폴로티셔츠"
    )


def test_build_candidate_always_computes_positive_band_price(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3", auto_migrate=True)
    skus = SkuRepository(db)
    sku = skus.create_sku(
        sku_id="sku_high_end_new",
        sku_code="447539828",
        content_uid="cu_high_end_new",
        title="[105] 아디다스 롱패딩",
        brand="adidas",
        category="패딩",
        size="105",
        gender_target=GenderTarget.MEN,
        state=SkuState.LISTED,
        base_list_price_krw=56_000,
        band_list_price_krw=0,
        sourced_at=datetime.now(KST).date().isoformat(),
        attributes={"market_tier": "HIGH_END"},
    )
    svc = CashflowService(db)
    cand = svc._build_candidate(sku, CashflowPolicy(), datetime.now(KST), None)
    assert cand is not None
    assert isinstance(cand.recommended_band_price_krw, int)
    assert cand.recommended_band_price_krw > 0


def test_band_job_allows_single_photo_and_auto_bumps_imminent_schedule(tmp_path: Path) -> None:
    img = tmp_path / "a.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 64)
    imminent = (datetime.now(KST) + timedelta(minutes=2)).replace(second=0, microsecond=0)
    imminent = imminent - timedelta(minutes=imminent.minute % 10)
    bumped_iso = _ensure_future_10min_schedule(imminent.isoformat(timespec="seconds"))
    bumped = datetime.fromisoformat(bumped_iso)
    assert bumped >= datetime.now(KST) + timedelta(minutes=14)
    assert bumped.minute % 10 == 0
    job = BandJob(photos=[str(img)], content="[M] 테스트\n9,000", scheduled_at=bumped_iso)
    job.validate()


def test_cross_linker_allows_multiple_band_rotation_posts_per_sku(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3", auto_migrate=True)
    skus = SkuRepository(db)
    skus.create_sku(
        sku_id="sku_rot_1",
        sku_code="999001",
        content_uid="cu_rot_1",
        title="[M] 나이키 바람막이 자켓",
        brand="NIKE",
        category="아우터",
        size="M",
        gender_target=GenderTarget.MEN,
        state=SkuState.LISTED,
        base_list_price_krw=35_000,
    )
    brepo = BandLedgerRepository(db)
    now_iso = datetime.now(KST).isoformat(timespec="seconds")
    brepo.upsert_posts(
        [
            BandLedgerPost(
                band_pid=pid,
                post_uid=pid,
                account_id="default",
                post_url=f"https://band.us/band/72376285/post/{pid.split('_')[1]}",
                title="[M] 나이키 바람막이 자켓",
                brand="NIKE",
                size="M",
                category="아우터",
                gender_target="MEN",
                list_price_krw=12_000,
                post_status="ACTIVE",
                posted_at=now_iso,
            )
            for pid in ("72376285_100001", "72376285_105062")
        ]
    )
    res = ChannelCrossLinker(db).reconcile_band_to_skus(days=30, enable_visual_pass=False)
    assert isinstance(res, dict)
    with db.read_connection() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM cross_channel_links WHERE sku_id = 'sku_rot_1' AND channel_code = 'band';"
        ).fetchone()[0]
    assert cnt == 2


def test_storage_janitor_collects_v3_cache_and_backup_dirs(tmp_path: Path) -> None:
    for rel in ("media_vault/hub_fetched", ".thumb_cache", "backups_v3", "v3_state"):
        (tmp_path / rel).mkdir(parents=True, exist_ok=True)
    buckets = HubStorageJanitor(tmp_path)._collect_bucket_dirs()
    names = {p.name for plist in buckets.values() for p in plist}
    assert {"hub_fetched", ".thumb_cache", "backups_v3", "v3_state"}.issubset(names)


def test_mission_control_auto_estimates_weight_cost_5000_per_kg(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3", auto_migrate=True)
    SkuRepository(db).create_sku(
        sku_id="sku_sold_1",
        sku_code="555111",
        content_uid="cu_sold_1",
        title="[L] 노스페이스 덕다운 패딩",
        brand="THE NORTH FACE",
        category="패딩",
        size="L",
        gender_target=GenderTarget.MEN,
        state=SkuState.SOLD,
        base_list_price_krw=80_000,
        final_sold_price=50_000,
        sold_channel=ChannelCode.BAND,
        sourcing_cost_krw=0,
    )
    snap = MissionControlReadRepository(db).read_ledger_data(datetime.now(KST))
    assert snap.inventory.revenue_krw == 50_000
    assert snap.inventory.cost_krw > 0
    assert snap.inventory.net_margin_krw == 50_000 - snap.inventory.cost_krw


def test_api_clockwork_async_and_media_etag_304() -> None:
    called: list[tuple[str, str | None]] = []

    class _FakeDaemon:
        def trigger_gear_async(self, store_id: str, gear_id: str | None = None) -> dict:
            called.append((store_id, gear_id))
            return {"accepted": True, "running": True, "store_id": store_id, "gear_id": gear_id or "auto"}

        def get_media_image(self, store_id: str, **kwargs):
            return b"fake-jpeg-bytes", "image/jpeg"

    fake_daemon = _FakeDaemon()
    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                daemon_bridge=SimpleNamespace(daemon=fake_daemon, is_attached=True),
                settings=SimpleNamespace(env="test"),
            )
        )
    )
    res = pwa_clockwork_run("ninety_nine", req, body={"gear_id": "band_incremental_sync"})
    assert res["accepted"] is True
    assert called == [("ninety_nine", "band_incremental_sync")]

    r1 = serve_media(fake_daemon, store_id="ninety_nine", kind="sku", entity_id="s1", idx=0, size="thumb")
    assert r1.status_code == 200
    etag = r1.headers["etag"]
    r2 = serve_media(
        fake_daemon,
        store_id="ninety_nine",
        kind="sku",
        entity_id="s1",
        idx=0,
        size="thumb",
        if_none_match=etag,
    )
    assert r2.status_code == 304
