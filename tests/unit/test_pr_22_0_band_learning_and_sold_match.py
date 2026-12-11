"""PR-22.0 BAND history learning and user-confirmed sold matching tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QMessageBox

from nnos.domain.entities import KST, Sku
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.hud.widgets.band_sold_match_dialog import BandSoldMatchDialog
from nnos.intelligence.band_market_learner import (
    BandLearnedPricer,
    diagnose_unsold_posts,
    evaluate_band_sale_signal,
    parse_band_posts_html,
)
from nnos.intelligence.band_sold_matcher import BandSoldMatchCandidate, BandSoldMatcher
from nnos.ledger.band_learning_repo import BandLearningRepository, BandMarketPost
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.cashflow_service import (
    CashflowServiceMixin,
    summarize_band_sales_by_date,
)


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
        read_count=12,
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


def test_only_confirmed_candidates_mark_sold_and_hide_bunjang(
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

    class Registry:
        def list_by_channel(self, channel):
            return []

    runtime = object.__new__(CashflowServiceMixin)
    runtime.db = ledger_db
    runtime.channel_registry = Registry()
    hidden_calls = []

    def set_hidden(sku_ids, *, hidden):
        hidden_calls.append((list(sku_ids), hidden))
        return {"changed_sku_ids": list(sku_ids), "failed": []}

    runtime.set_bunjang_hidden_batch = set_hidden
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
    assert result["bunjang_hidden"] == [first.sku_id]
    assert hidden_calls == [([first.sku_id], True)]
    sold_sku = SkuRepository(ledger_db).get_sku(first.sku_id)
    unchecked_sku = SkuRepository(ledger_db).get_sku(second.sku_id)
    assert sold_sku is not None
    assert unchecked_sku is not None
    assert sold_sku.state == SkuState.SOLD
    assert sold_sku.sold_channel == ChannelCode.BAND
    assert sold_sku.sold_account_id == "slot2"
    assert (
        listing_repo.get_listing(first_listing.listing_id).listing_status
        == ListingStatus.ACTIVE
    )
    assert (
        listing_repo.get_listing(second_listing.listing_id).listing_status
        == ListingStatus.ACTIVE
    )
    assert unchecked_sku.state != SkuState.SOLD


def _band_card_html(post_id: str, body: str, comments: str = "") -> str:
    return f"""
    <article class="postLayoutView">
      <div class="cContentsCard">
        <div data-viewname="DPostAuthorView">
          <a class="text" href="/band/123/post/{post_id}">게시글</a>
        </div>
        <div data-viewname="DPostTextView">
          <div class="postText _postText"><p class="txtBody">{body}</p></div>
        </div>
        <div data-viewname="DPostCountView">
          <button class="comment _commentCountBtn"><span class="count">0</span></button>
        </div>
        <div data-viewname="DPostCommentMainView">
          <div data-viewname="DCommentListCollectionView">{comments}</div>
        </div>
      </div>
    </article>
    """


def test_band_comment_verdict_confirmed_bid_and_running() -> None:
    confirmed_html = _band_card_html(
        "confirmed", "나이키 자켓 5.000", '<li class="commentItem">@베가 11</li>'
    )
    confirmed = parse_band_posts_html(confirmed_html, is_own_post=True)[0]
    signal = evaluate_band_sale_signal(
        confirmed.comments_summary,
        comment_count=confirmed.comment_count,
        list_price_krw=confirmed.list_price_krw,
    )
    assert signal.status_label == "낙찰 확정"
    assert signal.is_sold is True
    assert signal.sold_price_krw == 11_000
    assert confirmed.sold_price_krw == 11_000

    bid_html = _band_card_html(
        "bid", "나이키 자켓 5.000", '<li class="commentItem">7</li>'
    )
    bid = parse_band_posts_html(bid_html, is_own_post=True)[0]
    bid_signal = evaluate_band_sale_signal(
        bid.comments_summary,
        comment_count=bid.comment_count,
        list_price_krw=bid.list_price_krw,
    )
    assert bid_signal.status_label == "입찰 후보"
    assert bid_signal.is_sold is True
    assert bid_signal.sold_price_krw == 7_000

    running_html = _band_card_html("running", "나이키 자켓 5.000")
    running = parse_band_posts_html(running_html, is_own_post=True)[0]
    running_signal = evaluate_band_sale_signal(
        running.comments_summary,
        comment_count=running.comment_count,
        list_price_krw=running.list_price_krw,
    )
    assert running_signal.status_label == "진행중"
    assert running_signal.is_sold is False
    assert running_signal.sold_price_krw is None
    assert running.is_sold == 0


def test_matcher_matches_by_title_without_visual_vectors() -> None:
    matcher = BandSoldMatcher.__new__(BandSoldMatcher)
    post = replace(
        _post("title-only", is_sold=True, price=5_000, own=True),
        body_text="나이키 여성 자켓 사이즈 M",
    )
    sku = replace(_sku(), title="[당일발송] 여성 자켓")
    results = matcher.find_candidates(
        [sku],
        [post],
        visual_vectors={},
        sku_vectors={},
    )
    assert results
    assert results[0].sku_id == sku.sku_id
    assert results[0].tier in {"HIGH", "MEDIUM"}
    assert "제목 일치" in results[0].rationale


def test_inventory_band_scan_renders_winner_bid_running_order(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    view = InventoryMatrixView(
        ledger_db, runtime=SimpleNamespace(chrome_background_mode=False)
    )
    try:
        assert not hasattr(view, "band_blind_checkbox")
        assert view._runtime.chrome_background_mode is False
        view._apply_band_scan_result(
            {
                "rows": [
                    {
                        "account_id": "slot2",
                        "status_label": "진행중",
                        "sold_price_krw": None,
                        "title": "진행중 게시물",
                        "comment_count": 0,
                        "winning_or_last_comment": "",
                        "post_url": "https://www.band.us/band/1/post/running",
                        "matched_sku_id": "",
                        "matched_sku_title": "",
                        "match_rationale": "미매칭",
                        "candidate": None,
                    },
                    {
                        "account_id": "default",
                        "status_label": "입찰 후보",
                        "sold_price_krw": 7_000,
                        "title": "입찰 게시물",
                        "comment_count": 1,
                        "winning_or_last_comment": "7",
                        "post_url": "https://www.band.us/band/1/post/bid",
                        "matched_sku_id": "",
                        "matched_sku_title": "",
                        "match_rationale": "미매칭",
                        "candidate": None,
                    },
                    {
                        "account_id": "default",
                        "status_label": "낙찰 확정",
                        "sold_price_krw": 11_000,
                        "title": "낙찰 게시물",
                        "comment_count": 1,
                        "winning_or_last_comment": "@베가 11",
                        "post_url": "https://www.band.us/band/1/post/won",
                        "matched_sku_id": "sku-1",
                        "matched_sku_title": "여성 자켓",
                        "match_rationale": "제목 일치",
                        "candidate": None,
                    },
                ]
            }
        )
        assert view.band_status_filter_buttons["낙찰 확정"].isChecked()
        assert view.band_sold_table.rowCount() == 1
        view.band_status_filter_buttons["ALL"].click()
        statuses = [
            view.band_sold_table.item(row, 2).text()
            for row in range(view.band_sold_table.rowCount())
        ]
        assert statuses == ["낙찰 확정", "입찰 후보", "진행중"]
        assert (
            view.band_sold_table.item(0, 0).checkState()
            == Qt.CheckState.Checked
        )
        assert (
            view.band_sold_table.item(1, 0).checkState()
            == Qt.CheckState.Unchecked
        )
        assert (
            "낙찰 확정(대기) 1건 · 입찰 후보 1건 · 판매확정 완료 0건 · 전체 3건"
            in view.band_summary_label.text()
        )
    finally:
        view.close()
    _ = qapp


def test_summarize_band_sales_by_date_groups_sales_and_excludes_running() -> None:
    summary = summarize_band_sales_by_date(
        [
            {
                "posted_at": "2026-12-10T09:00:00+09:00",
                "status_label": "낙찰 확정",
                "sold_price_krw": 10_000,
                "list_price_krw": 9_000,
                "title": "나이키 자켓",
                "size": "M",
            },
            {
                "posted_at": "2026-12-10T18:00:00+09:00",
                "status_label": "입찰 후보",
                "sold_price_krw": None,
                "list_price_krw": 5_000,
                "title": "리바이스 팬츠",
                "size": "L",
            },
            {
                "posted_at": "2026-12-09T12:00:00+09:00",
                "status_label": "낙찰 확정",
                "sold_price_krw": 30_000,
                "list_price_krw": 25_000,
                "title": "아디다스 후드",
                "size": "",
            },
            {
                "posted_at": "2026-12-09T20:00:00+09:00",
                "status_label": "진행중",
                "sold_price_krw": None,
                "list_price_krw": 99_000,
                "title": "진행중 게시물",
                "size": "XL",
            },
            {
                "posted_at": "",
                "status_label": "입찰 후보",
                "sold_price_krw": 7_000,
                "list_price_krw": 0,
                "title": "날짜 미상 자켓",
                "size": "S",
            },
        ]
    )

    assert summary["days"] == 3
    assert summary["total_sold_count"] == 4
    assert summary["total_confirmed_count"] == 2
    assert summary["total_bid_candidate_count"] == 2
    assert summary["total_amount_krw"] == 52_000
    dates = summary["dates"]
    assert [group["date"] for group in dates] == [
        "2026-12-10",
        "2026-12-09",
        "날짜 미상",
    ]

    newest = dates[0]
    assert newest["sold_count"] == 2
    assert newest["confirmed_count"] == 1
    assert newest["bid_candidate_count"] == 1
    assert newest["total_amount_krw"] == 15_000
    assert newest["items_summary"] == (
        "[M] 나이키 자켓 (10,000원), [L] 리바이스 팬츠 (5,000원)"
    )
    assert dates[1]["total_amount_krw"] == 30_000
    assert dates[1]["items_summary"] == "아디다스 후드 (30,000원)"
    assert dates[2]["total_amount_krw"] == 7_000


def test_inventory_band_daily_table_filters_sold_table_by_date(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    view = InventoryMatrixView(ledger_db)
    try:
        view._apply_band_scan_result(
            {
                "rows": [
                    {
                        "posted_at": "2026-12-10T09:00:00+09:00",
                        "status_label": "낙찰 확정",
                        "sold_price_krw": 10_000,
                        "list_price_krw": 9_000,
                        "title": "나이키 자켓",
                        "size": "M",
                    },
                    {
                        "posted_at": "2026-12-10T18:00:00+09:00",
                        "status_label": "입찰 후보",
                        "sold_price_krw": 5_000,
                        "list_price_krw": 5_000,
                        "title": "리바이스 팬츠",
                        "size": "L",
                    },
                    {
                        "posted_at": "2026-12-09T12:00:00+09:00",
                        "status_label": "낙찰 확정",
                        "sold_price_krw": 30_000,
                        "list_price_krw": 25_000,
                        "title": "아디다스 후드",
                        "size": "",
                    },
                    {
                        "posted_at": "2026-12-09T20:00:00+09:00",
                        "status_label": "진행중",
                        "sold_price_krw": None,
                        "list_price_krw": 99_000,
                        "title": "진행중 게시물",
                        "size": "XL",
                    },
                ]
            }
        )
        view.band_status_filter_buttons["ALL"].click()

        assert view.band_daily_table.rowCount() == 2
        assert view.band_daily_table.item(0, 0).text() == "2026-12-10"
        assert view.band_daily_table.item(0, 1).text() == "2"
        assert view.band_daily_table.item(0, 4).text() == "₩15,000"
        assert "누적 판매 3건 (낙찰 확정 2건 · 입찰 후보 1건)" in (
            view.band_sales_total_label.text()
        )
        assert "누적 판매금액 ₩45,000" in view.band_sales_total_label.text()
        assert view.band_sold_table.rowCount() == 4

        view.band_daily_table.cellClicked.emit(0, 0)
        assert view.band_date_combo.currentData() == "2026-12-10"
        assert view.band_sold_table.rowCount() == 2
        assert {
            view.band_sold_table.item(row, 9).text()
            for row in range(view.band_sold_table.rowCount())
        } == {"2026-12-10"}

        view.band_date_clear_button.click()
        assert view.band_date_combo.currentData() == ""
        assert view.band_sold_table.rowCount() == 4
    finally:
        view.close()
    _ = qapp
