"""PR-22.0 BAND history learning and user-confirmed sold matching tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox

from nnos.channels.base import MutationOutcome
from nnos.domain.entities import KST, Sku
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.hud.widgets.band_sold_match_dialog import BandSoldMatchDialog
from nnos.intelligence.band_market_learner import (
    BandLearnedPricer,
    diagnose_unsold_posts,
)
from nnos.intelligence.band_sold_matcher import BandSoldMatchCandidate, BandSoldMatcher
from nnos.ledger.band_learning_repo import BandLearningRepository, BandMarketPost
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.cashflow_service import CashflowServiceMixin


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-band-learning-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "band-learning.sqlite3")
    yield db
    db.close()


def _post(
    uid: str,
    *,
    is_sold: bool,
    price: int,
    gender: str = "WOMEN",
    own: bool = False,
    embedding=None,
) -> BandMarketPost:
    return BandMarketPost(
        post_uid=uid,
        post_url=f"https://www.band.us/band/123/post/{uid}",
        posted_at="2026-12-01T10:00:00+09:00",
        account_id="slot2" if own else "feed",
        is_own_post=int(own),
        body_text="나이키 여성 자켓 사이즈 M",
        brand="나이키",
        size="M",
        gender_target=gender,
        category="아우터",
        list_price_krw=price,
        is_sold=int(is_sold),
        sold_price_krw=price if is_sold else None,
        visual_embedding=embedding,
    )


def _sku() -> Sku:
    return Sku(
        sku_id="sku-1",
        sku_code="NN-TEST-1",
        content_uid="content-1",
        state=SkuState.LISTED,
        title="여성 자켓",
        brand="Nike",
        size="M",
        category="아우터",
        gender_target=GenderTarget.WOMEN,
    )


def test_migration_repository_upsert_and_visual_index(ledger_db: LedgerDatabase) -> None:
    repository = BandLearningRepository(ledger_db)
    first = _post("post-1", is_sold=True, price=5_000, embedding=np.array([3, 4]))
    assert repository.upsert_posts([first]) == 1
    assert repository.upsert_posts(
        [{"post_uid": "post-1", "post_url": first.post_url, "posted_at": first.posted_at,
          "comment_count": 2, "is_sold": 1, "sold_price_krw": 5_000}]
    ) == 1
    listed = repository.list_recent_posts(60)
    assert len(listed) == 1
    assert listed[0].comment_count == 2
    assert listed[0].embedding_dim == 2
    visual_index = repository.load_visual_index(60)
    assert len(visual_index) == 1
    assert np.linalg.norm(visual_index[0][2]) == pytest.approx(1.0)
    summary = repository.get_learning_summary()
    assert summary["sold_count"] == 1
    assert summary["avg_sold_price_krw"] == 5_000


def test_unsold_diagnosis_flags_price_and_women_kids_floor() -> None:
    sold = _post("sold", is_sold=True, price=5_000)
    unsold = _post("unsold", is_sold=False, price=8_000)
    diagnosed = diagnose_unsold_posts(
        [unsold], comparables=[sold], now=datetime(2026, 12, 9, tzinfo=KST)
    )
    assert diagnosed[0].unsold_reason == "가격과다"
    no_sold = diagnose_unsold_posts(
        [_post("womens", is_sold=False, price=8_000)],
        comparables=[],
        now=datetime(2026, 12, 9, tzinfo=KST),
    )
    assert no_sold[0].unsold_reason == "여성/아동 단가초과"


def test_pricer_prefers_sold_median_over_unsold_resistance(ledger_db: LedgerDatabase) -> None:
    repository = BandLearningRepository(ledger_db)
    repository.upsert_posts(
        [
            _post("sold-a", is_sold=True, price=5_000),
            _post("sold-b", is_sold=True, price=5_000),
            _post("unsold-a", is_sold=False, price=7_000),
        ]
    )
    recommendation = BandLearnedPricer(ledger_db).recommend(_sku())
    assert recommendation.learned
    assert recommendation.price_krw == 5_000
    assert recommendation.sold_samples == 2


def test_matcher_high_and_medium_tiers() -> None:
    matcher = BandSoldMatcher.__new__(BandSoldMatcher)
    high = matcher.find_candidates(
        [_sku()],
        [_post("high", is_sold=True, price=5_000, own=True)],
        visual_vectors={"high": np.array([1.0, 0.0])},
        sku_vectors={"sku-1": np.array([1.0, 0.0])},
    )
    medium = matcher.find_candidates(
        [_sku()],
        [_post("medium", is_sold=True, price=5_000, own=True)],
        visual_vectors={"medium": np.array([0.8, 0.6])},
        sku_vectors={"sku-1": np.array([1.0, 0.0])},
    )
    assert high[0].tier == "HIGH"
    assert medium[0].tier == "MEDIUM"


def test_comparison_dialog_high_checked_medium_unchecked(qapp: QApplication) -> None:
    candidate = BandSoldMatcher.__new__(BandSoldMatcher).find_candidates(
        [_sku()],
        [_post("high", is_sold=True, price=5_000, own=True)],
        visual_vectors={"high": np.array([1.0, 0.0])},
        sku_vectors={"sku-1": np.array([1.0, 0.0])},
    )[0]
    high = candidate
    medium = replace(candidate, sku_id="sku-2", tier="MEDIUM")
    dialog = BandSoldMatchDialog([high, medium])
    assert [candidate.tier for candidate in dialog.selected_candidates()] == ["HIGH"]
    dialog._set_all(False)
    assert dialog.selected_candidates() == []


def test_only_confirmed_candidates_mark_sold_and_delete_bunjang(
    ledger_db: LedgerDatabase,
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uow = LedgerUnitOfWork(ledger_db)
    first = uow.register_sku(
        sku_code="NN-BAND-CONFIRMED",
        content_uid="band-confirmed",
        title="확인 상품",
        brand="나이키",
        size="M",
        category="아우터",
        sourcing_cost_krw=1_000,
        base_list_price_krw=10_000,
        band_list_price_krw=5_000,
    )
    second = uow.register_sku(
        sku_code="NN-BAND-UNCHECKED",
        content_uid="band-unchecked",
        title="미선택 상품",
        brand="아디다스",
        size="L",
        category="상의",
        sourcing_cost_krw=1_000,
        base_list_price_krw=10_000,
        band_list_price_krw=5_000,
    )
    listing_repo = ListingRepository(ledger_db)
    first_listing = listing_repo.create_listing(
        sku_id=first.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="remote-first",
        remote_url="https://example.invalid/first",
        listed_price_krw=10_000,
        listing_status=ListingStatus.ACTIVE,
    )
    second_listing = listing_repo.create_listing(
        sku_id=second.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="remote-second",
        remote_url="https://example.invalid/second",
        listed_price_krw=10_000,
        listing_status=ListingStatus.ACTIVE,
    )

    class Adapter:
        account_id = "default"
        deleted: list[str] = []

        def delete_listings_remote_batch(self, listings):
            self.deleted.extend(item.sku_id for item in listings)
            return {
                item.listing_id: MutationOutcome(
                    succeeded=True,
                    verified=True,
                    remote_listing_id=item.remote_listing_id,
                )
                for item in listings
            }

    adapter = Adapter()

    class Registry:
        def list_by_channel(self, channel):
            return [adapter] if channel == ChannelCode.BUNJANG else []

    runtime = object.__new__(CashflowServiceMixin)
    runtime.db = ledger_db
    runtime.channel_registry = Registry()
    candidate = BandSoldMatchCandidate(
        sku_id=first.sku_id,
        sku_title="확인 상품",
        brand="나이키",
        size="M",
        post_uid="band-post-1",
        post_url="https://band/post/1",
        post_text="판매완료",
        thumbnail_path="",
        visual_similarity=0.98,
        text_similarity=0.95,
        combined_similarity=0.97,
        tier="HIGH",
        rationale="검증 후보",
        account_id="slot2",
    )
    selected_results = []
    dialog = BandSoldMatchDialog(
        [candidate],
        confirm_callback=lambda selected: selected_results.append(
            runtime.confirm_band_sold_match_candidates(selected)
        ),
    )
    monkeypatch.setattr(
        "nnos.hud.widgets.band_sold_match_dialog.QMessageBox.question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    dialog.execute_button.click()
    result = selected_results[0]

    assert result["os_marked_sold"] == [first.sku_id]
    assert result["bunjang_deleted"] == [first.sku_id]
    assert adapter.deleted == [first.sku_id]
    sold_sku = SkuRepository(ledger_db).get_sku(first.sku_id)
    unchecked_sku = SkuRepository(ledger_db).get_sku(second.sku_id)
    assert sold_sku is not None
    assert unchecked_sku is not None
    assert sold_sku.state == SkuState.SOLD
    assert sold_sku.sold_channel == ChannelCode.BAND
    assert sold_sku.sold_account_id == "slot2"
    assert (
        listing_repo.get_listing(first_listing.listing_id).listing_status
        == ListingStatus.DELISTED
    )
    assert (
        listing_repo.get_listing(second_listing.listing_id).listing_status
        == ListingStatus.ACTIVE
    )
    assert unchecked_sku.state != SkuState.SOLD
