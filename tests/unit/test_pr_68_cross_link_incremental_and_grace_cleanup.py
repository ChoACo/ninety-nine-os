"""PR-68 regressions: exact title & size-alias 1:1 linking, incremental Band scan, 3d cleanup."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from nnos.domain.entities import KST, Sku
from nnos.domain.enums import (
    ChannelCode,
    GenderTarget,
    ListingStatus,
    SkuState,
)
from nnos.intelligence.channel_cross_linker import score_band_to_sku
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.bunjang_service import BunjangServiceMixin
from nnos.services.cashflow_reconcile import (
    canonical_size_token,
    strict_brand_and_size_compatible,
)


def _sample_sku(
    *,
    sku_id: str = "sku-nike-3xl",
    title: str = "[3XL] 나이키 바람막이 배색 스우시 로고 후드 집업 점퍼 아우터",
    brand: str = "나이키",
    category: str = "아우터 > 바람막이",
    gender: GenderTarget = GenderTarget.MEN,
    size: str = "3XL",
) -> Sku:
    return Sku(
        sku_id=sku_id,
        sku_code="NN-0001",
        content_uid=f"uid-{sku_id}",
        state=SkuState.LISTED,
        title=title,
        brand=brand,
        category=category,
        gender_target=gender,
        size=size,
        base_list_price_krw=32000,
        band_list_price_krw=5000,
        sourced_at="2026-12-10T10:00:00+09:00",
    )


def test_size_equivalence_and_exact_title_priority_match() -> None:
    """XXXL vs 3XL and exact normalized title match must link 1:1 without false rejection."""
    assert canonical_size_token("XXXL") == "3XL"
    assert canonical_size_token("XXL") == "2XL"
    assert canonical_size_token("XXXXL") == "4XL"

    assert strict_brand_and_size_compatible(
        "나이키",
        "[3XL] 나이키 바람막이 배색 스우시 로고 후드 집업 점퍼 아우터",
        "XXXL",
        "나이키",
        "[3XL] 나이키 바람막이 배색 스우시 로고 후드 집업 점퍼 아우터",
        "3XL",
    )
    assert not strict_brand_and_size_compatible(
        "나이키",
        "[L] 나이키 바람막이",
        "L",
        "나이키",
        "[XL] 나이키 바람막이",
        "XL",
    )

    post = BandLedgerPost(
        band_pid="104873",
        post_uid="band-uid-104873",
        post_url="https://band.us/band/1/post/104873",
        account_id="default",
        title="[3XL] 나이키 바람막이 배색 스우시 로고 후드 집업 점퍼 아우터",
        brand="나이키",
        category="패딩/점퍼",
        gender_target="UNISEX",
        size="XXXL",
        list_price_krw=5000,
        sold_price_krw=8000,
        post_status="SOLD",
        posted_at="2026-12-14",
    )
    sku = _sample_sku()
    candidate = score_band_to_sku(post, sku)
    assert candidate is not None
    assert candidate.sku_id == sku.sku_id
    assert candidate.confidence >= 0.98
    assert candidate.match_status == "AUTO_HIGH"


def test_exact_title_match_still_blocks_contradictory_known_brands() -> None:
    """Even if titles look identical, explicitly conflicting known brands stay blocked."""
    post = BandLedgerPost(
        band_pid="999",
        post_uid="band-uid-999",
        post_url="https://band.us/band/1/post/999",
        account_id="default",
        title="[L] 베이직 집업 바람막이 아우터",
        brand="아디다스",
        category="아우터",
        gender_target="UNISEX",
        size="L",
    )
    sku = _sample_sku(
        sku_id="sku-other-brand",
        title="[L] 베이직 집업 바람막이 아우터",
        brand="나이키",
        size="L",
    )
    assert score_band_to_sku(post, sku) is None


def test_grace_cleanup_targets_auto_reconciles_band_sold_and_parses_dates(
    tmp_path: Path,
) -> None:
    """Band-sold linked SKU past 3 days is auto-reconciled to SOLD and marked eligible."""
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    band_repo = BandLedgerRepository(db)

    with db.write_transaction():
        sku = sku_repo.create_sku(
            sku_id="sku-grace-1",
            sku_code="NN-0001",
            content_uid="uid-sku-grace-1",
            state=SkuState.LISTED,
            title="[3XL] 나이키 바람막이 배색 스우시 로고 후드 집업 점퍼 아우터",
            brand="나이키",
            category="아우터 > 바람막이",
            gender_target=GenderTarget.MEN,
            size="3XL",
            base_list_price_krw=32000,
            band_list_price_krw=5000,
        )
        listing_repo.create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            remote_listing_id="458808072",
            remote_url="https://m.bunjang.co.kr/products/458808072",
            listed_price_krw=32000,
            listing_status=ListingStatus.ACTIVE,
        )
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="104873",
                post_uid="uid-104873",
                post_url="https://band.us/band/1/post/104873",
                account_id="default",
                title=sku.title,
                brand="나이키",
                category="아우터",
                gender_target="UNISEX",
                size="3XL",
                list_price_krw=5000,
                sold_price_krw=8000,
                post_status="SOLD",
                posted_at="2026.12.10",
            )
        ]
    )
    band_repo.set_manual_cross_link("104873", sku.sku_id)

    service = BunjangServiceMixin.__new__(BunjangServiceMixin)
    service.db = db
    now = datetime(2026, 12, 14, 22, 0, tzinfo=KST)
    targets = service.list_band_sold_bunjang_cleanup_targets(grace_days=3, now=now)
    assert len(targets) == 1
    assert targets[0]["sku_id"] == sku.sku_id
    assert targets[0]["eligible"] is True
    assert targets[0]["days_elapsed"] >= 4.0


def test_incremental_band_scan_default_and_method_present() -> None:
    """Band ledger service exposes fast incremental scan and UI defaults to 3-day window."""
    bls_src = Path("src/nnos/services/band_ledger_service.py").read_text(encoding="utf-8")
    tab_src = Path("src/nnos/hud/views/inventory_matrix_band_tab.py").read_text(
        encoding="utf-8"
    )
    assert "def import_band_incremental_ledger(" in bls_src
    assert "incremental = days <= 7" in bls_src
    assert "reconcile_band_sold_to_os(" in bls_src
    assert "days=3, background=background, progress_callback=report" in tab_src
