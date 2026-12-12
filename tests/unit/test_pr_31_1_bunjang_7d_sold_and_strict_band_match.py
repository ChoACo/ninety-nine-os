"""PR-31.1 regression tests for Bunjang sold sync and strict BAND matching."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from nnos.bootstrap import NnosRuntime
from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.registry import ChannelRegistry
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.hud.views.inventory_matrix_band_tab import BandSessionTabMixin
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.cashflow_reconcile import strict_brand_and_size_compatible


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "pr-31-1.sqlite3")
    yield db
    db.close()


class _RecentSoldAdapter(BunjangAdapter):
    def __init__(self, sold_pids: set[str]) -> None:
        super().__init__(transport=cast(Any, object()))
        self.sold_pids = sold_pids
        self.requested_days: int | None = None

    def sync_proshop_listings(self) -> dict[str, Any]:
        return {"listings": [], "scanned_pages": 1, "scanned_rows": 0}

    def fetch_recent_sold_pids(self, *, days: int = 7) -> set[str]:
        self.requested_days = days
        return self.sold_pids


def _runtime(db: LedgerDatabase, adapter: BunjangAdapter) -> NnosRuntime:
    registry = ChannelRegistry()
    registry.register(adapter)
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = db
    runtime.channel_registry = registry
    runtime.unit_of_work = LedgerUnitOfWork(db)
    return runtime


def test_missing_bunjang_pid_found_in_recent_sold_list_marks_sku_and_listing(
    ledger_db: LedgerDatabase,
) -> None:
    sku = SkuRepository(ledger_db).create_sku(
        sku_code="PR31-1-SOLD",
        content_uid="pr31-1-sold-content",
        state=SkuState.LISTED,
        title="DAKS wool knit",
        brand="DAKS",
        size="95",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=31_000,
    )
    listing = ListingRepository(ledger_db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="731000001",
        remote_url="https://m.bunjang.co.kr/products/731000001",
        listed_price_krw=31_000,
        listing_status=ListingStatus.ACTIVE,
    )
    adapter = _RecentSoldAdapter({"731000001"})

    result = _runtime(ledger_db, adapter).sync_bunjang_live_listings()

    synced_sku = SkuRepository(ledger_db).get_sku(sku.sku_id)
    synced_listing = ListingRepository(ledger_db).get_listing(listing.listing_id)
    assert adapter.requested_days == 7
    assert not result.get("failed"), result.get("failed")
    assert result["sold_detected_count"] == 1, result
    assert result["unconfirmed_count"] == 0
    assert synced_sku is not None
    assert synced_sku.state == SkuState.SOLD
    assert synced_sku.sold_channel == ChannelCode.BUNJANG
    assert synced_sku.sold_reference_url == listing.remote_url
    assert synced_listing is not None
    assert synced_listing.listing_status == ListingStatus.SOLD_HERE
    assert synced_listing.channel_payload["bunjang_sale_status"] == "판매완료"


@pytest.mark.parametrize(
    ("post_title", "post_brand", "post_size", "sku_title", "sku_brand", "sku_size"),
    [
        ("M 꼼데가르송 니트", "", "M", "[M] EIDER 니트", "EIDER", "M"),
        ("S 라이프워크 맨투맨", "", "S", "[S] 나이키 맨투맨", "나이키", "S"),
        (
            "S 내셔널지오그래픽 자켓",
            "",
            "S",
            "[L] NATIONAL GEOGRAPHIC 자켓",
            "NATIONAL GEOGRAPHIC",
            "L",
        ),
        ("150 닥스 셔츠", "", "150", "[150] POLO 셔츠", "POLO", "150"),
        ("105 디스커버리 패딩", "", "105", "[105] 닥스 패딩", "닥스", "105"),
        ("[95] 빈폴 니트", "", "95", "[95] SYSTEM 니트", "SYSTEM", "95"),
    ],
)
def test_screenshot_brand_or_size_conflicts_are_unmatched(
    post_title: str,
    post_brand: str,
    post_size: str,
    sku_title: str,
    sku_brand: str,
    sku_size: str,
) -> None:
    sku_rows = [("sku-wrong", sku_title, sku_brand, sku_size)]

    sku_id, rationale = BandSessionTabMixin._match_band_post(
        post_title, post_brand, post_size, sku_rows
    )

    assert sku_id == ""
    assert rationale == "미매칭"
    assert not strict_brand_and_size_compatible(
        post_brand,
        post_title,
        post_size,
        sku_brand,
        sku_title,
        sku_size,
    )


@pytest.mark.parametrize(
    ("post_title", "post_size", "sku_title", "sku_brand", "sku_size"),
    [
        (
            "S 내셔널지오그래픽 바람막이",
            "S",
            "[S] NATIONAL GEOGRAPHIC 바람막이",
            "NATIONAL GEOGRAPHIC",
            "S",
        ),
        (
            "[95] 빈폴 니트",
            "95",
            "[95] BEANPOLE 니트",
            "BEANPOLE",
            "95",
        ),
    ],
)
def test_same_brand_and_size_remains_matchable(
    post_title: str,
    post_size: str,
    sku_title: str,
    sku_brand: str,
    sku_size: str,
) -> None:
    sku_id, _rationale = BandSessionTabMixin._match_band_post(
        post_title,
        "",
        post_size,
        [("sku-correct", sku_title, sku_brand, sku_size)],
    )

    assert sku_id == "sku-correct"


def test_exact_post_url_link_overrides_inference_guard() -> None:
    from nnos.domain.entities import Sku
    from nnos.services.cashflow_service import _band_candidate_is_safe

    sku = Sku(
        sku_id="sku-linked",
        sku_code="PR31-1-LINKED",
        content_uid="pr31-1-linked-content",
        state=SkuState.LISTED,
        title="EIDER padded jacket",
        brand="EIDER",
        size="M",
    )
    candidate = type(
        "Candidate",
        (),
        {
            "sku_id": sku.sku_id,
            "post_url": "https://www.band.us/band/1/post/123",
            "post_text": "M 꼼데가르송 패딩",
        },
    )()

    assert _band_candidate_is_safe(
        candidate,
        sku,
        direct_url_owners={candidate.post_url: {sku.sku_id}},
    )


def test_size_alone_without_brand_or_title_evidence_is_rejected() -> None:
    assert not strict_brand_and_size_compatible(
        "", "M", "M", "", "M", "M"
    )
