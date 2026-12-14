"""PR-63 regressions: pre-21:00 Band bid guard, no-flash mount, dual-store & Band prewarm."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from nnos.domain.entities import KST
from nnos.intelligence.band_market_learner import (
    BAND_AUCTION_CLOSE_HOUR_KST,
    evaluate_band_sale_signal,
    is_band_post_before_auction_close,
    parse_band_posts_html,
)
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.services.cashflow_models import summarize_band_sales_by_date


def test_pre_2100_band_comments_stay_bidding_and_excluded_from_settlement() -> None:
    """Before 21:00 KST, non-mention bid comments on today's post must not become SOLD."""
    assert BAND_AUCTION_CLOSE_HOUR_KST == 21
    now_2055 = datetime(2026, 12, 14, 20, 55, 0, tzinfo=KST)
    now_2105 = datetime(2026, 12, 14, 21, 5, 0, tzinfo=KST)

    assert is_band_post_before_auction_close("2026-12-14T10:00:00+09:00", now_kst=now_2055) is True
    assert is_band_post_before_auction_close("2026-12-14T10:00:00+09:00", now_kst=now_2105) is False
    assert is_band_post_before_auction_close("2026-12-12T10:00:00+09:00", now_kst=now_2055) is False

    # Non-mention comments ("5 6 7") before 21:00 -> 입찰중 (마감전), is_sold=False
    pre_close = evaluate_band_sale_signal(
        ["5", "6", "7"],
        comment_count=3,
        list_price_krw=5_000,
        posted_at="2026-12-14T10:00:00+09:00",
        now_kst=now_2055,
    )
    assert pre_close.status_label == "입찰중 (마감전)"
    assert pre_close.is_sold is False
    assert pre_close.sold_price_krw == 7_000

    # Explicit @mention winner even before 21:00 -> 낙찰 확정, is_sold=True
    mentioned = evaluate_band_sale_signal(
        ["5", "6", "@인터넷 7"],
        comment_count=3,
        list_price_krw=5_000,
        posted_at="2026-12-14T10:00:00+09:00",
        now_kst=now_2055,
    )
    assert mentioned.status_label == "낙찰 확정"
    assert mentioned.is_sold is True
    assert mentioned.sold_price_krw == 7_000

    # After 21:00 KST, non-mention comments become 입찰 후보
    post_close = evaluate_band_sale_signal(
        ["5", "6", "7"],
        comment_count=3,
        list_price_krw=5_000,
        posted_at="2026-12-14T10:00:00+09:00",
        now_kst=now_2105,
    )
    assert post_close.status_label == "입찰 후보"

    # Daily settlement must exclude pre-close bidding and unconfirmed is_sold=False rows
    summary = summarize_band_sales_by_date(
        [
            {
                "posted_at": "2026-12-14T10:00:00+09:00",
                "status_label": "입찰중 (마감전)",
                "is_sold": False,
                "sold_price_krw": 7_000,
                "list_price_krw": 5_000,
                "title": "[2XL] 아디다스 바람막이",
                "size": "2XL",
            },
            {
                "posted_at": "2026-12-14T10:00:00+09:00",
                "status_label": "입찰 후보",
                "is_sold": False,
                "sold_price_krw": 8_000,
                "list_price_krw": 5_000,
                "title": "[3XL] 나이키 바람막이",
                "size": "3XL",
            },
            {
                "posted_at": "2026-12-12T10:00:00+09:00",
                "status_label": "판매확정",
                "is_sold": True,
                "sold_price_krw": 5_000,
                "list_price_krw": 5_000,
                "title": "[85] 베베드피노 바디수트",
                "size": "85",
            },
        ]
    )
    assert summary["total_sold_count"] == 1
    assert summary["total_amount_krw"] == 5_000
    assert [group["date"] for group in summary["dates"]] == ["2026-12-12"]


def test_parse_band_posts_html_respects_pre_2100_close_window() -> None:
    """Own-post HTML parsing before 21:00 KST must keep plain bids as is_sold=0."""
    html = """
    &lt;article class=&quot;postLayoutView&quot;&gt;
      <div class="cContentsCard">
        <div data-viewname="DPostAuthorView">
          <a class="text" href="/band/72376285/post/104876">게시글</a>
          <time>2026. 12. 14. 오전 10:00</time>
        </div>
        <div data-viewname="DPostTextView">
          <div class="postText _postText">
            <p class="txtBody">[2XL] adidas 아디다스 바람막이 5,000</p>
          </div>
        </div>
        <div data-viewname="DPostCountView">
          <button class="comment _commentCountBtn"><span class="count">3</span></button>
        </div>
        <div data-viewname="DPostCommentMainView">
          <div data-viewname="DCommentListCollectionView">
            <li class="commentItem">5</li>
            <li class="commentItem">6</li>
            <li class="commentItem">7</li>
          </div>
        </div>
      </div>
    &lt;/article&gt;
    """
    now_2055 = datetime(2026, 12, 14, 20, 55, 0, tzinfo=KST)
    posts = parse_band_posts_html(html, is_own_post=True, now=now_2055)
    assert len(posts) == 1
    assert posts[0].is_sold == 0
    assert posts[0].sold_price_krw == 7_000


def test_band_ledger_repo_self_heals_premature_sold_and_preserves_confirmed(
    tmp_path: Path,
) -> None:
    """upsert_posts self-heals premature unconfirmed SOLD while preserving @mention SOLD."""
    db = LedgerDatabase(tmp_path / "nnos.sqlite3")
    try:
        repo = BandLedgerRepository(db)
        repo.upsert_posts(
            [
                BandLedgerPost(
                    band_pid="72376285_104876",
                    post_uid="72376285_104876",
                    post_url="https://www.band.us/band/72376285/post/104876",
                    title="[2XL] 아디다스 바람막이",
                    list_price_krw=5_000,
                    sold_price_krw=7_000,
                    post_status="SOLD",
                    comment_count=3,
                    winning_comment="5 6 7",
                    posted_at="2026-12-14T10:00:00+09:00",
                ),
                BandLedgerPost(
                    band_pid="72376285_104753",
                    post_uid="72376285_104753",
                    post_url="https://www.band.us/band/72376285/post/104753",
                    title="[85] 베베드피노 바디수트",
                    list_price_krw=5_000,
                    sold_price_krw=5_000,
                    post_status="SOLD",
                    comment_count=2,
                    winning_comment="@인터넷 5",
                    posted_at="2026-12-12T10:00:00+09:00",
                ),
            ]
        )

        # Re-upsert pre-close BIDDING on both: unconfirmed heals to BIDDING, @mention stays SOLD
        repo.upsert_posts(
            [
                BandLedgerPost(
                    band_pid="72376285_104876",
                    post_uid="72376285_104876",
                    post_url="https://www.band.us/band/72376285/post/104876",
                    title="[2XL] 아디다스 바람막이",
                    list_price_krw=5_000,
                    sold_price_krw=7_000,
                    post_status="BIDDING",
                    comment_count=3,
                    winning_comment="5 6 7",
                    posted_at="2026-12-14T10:00:00+09:00",
                ),
                BandLedgerPost(
                    band_pid="72376285_104753",
                    post_uid="72376285_104753",
                    post_url="https://www.band.us/band/72376285/post/104753",
                    title="[85] 베베드피노 바디수트",
                    list_price_krw=5_000,
                    sold_price_krw=5_000,
                    post_status="BIDDING",
                    comment_count=2,
                    winning_comment="@인터넷 5",
                    posted_at="2026-12-12T10:00:00+09:00",
                ),
            ]
        )

        unconfirmed = repo.get_post("72376285_104876")
        confirmed = repo.get_post("72376285_104753")
        assert unconfirmed is not None and unconfirmed.post_status == "BIDDING"
        assert confirmed is not None and confirmed.post_status == "SOLD"
    finally:
        db.close()


def test_app_wiring_no_flash_widget_flags_eager_damine_and_band_prewarm() -> None:
    """Verify source wiring for widget flags, eager Damine startup, and Bunjang+Band prewarm."""
    app_src = Path("src/nnos/hud/app.py").read_text(encoding="utf-8")
    cashflow_src = (
        Path("src/nnos/services/cashflow_service.py").read_text(encoding="utf-8")
        + "\n"
        + Path("src/nnos/services/band_ledger_service.py").read_text(encoding="utf-8")
    )

    # 1) MissionControlWindow takes window_flags at init (no post-init setWindowFlags flash)
    assert "window_flags: Qt.WindowType | None = None" in app_src
    assert "window_flags=Qt.WindowType.Widget" in app_src
    assert "window.setWindowFlags(Qt.WindowType.Widget)" not in app_src

    # 2) Startup activates both stores so Damine's 21:00 timer runs immediately
    assert "eager_init_damine: bool = False" in app_src
    assert "eager_init_damine=not args.smoke_test" in app_src
    assert 'self._initialize_store("damine")' in app_src

    # 3) Startup prewarms both Bunjang role tabs and Naver Band sessions with staggered timing
    assert "warm_band_sessions" in app_src
    assert "def warm_band_sessions(" in cashflow_src
    assert 'delay_ms = 9_000 if self.store_profile_id == "damine" else 4_000' in app_src
