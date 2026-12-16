"""Regression tests for absolute @mention winner rule and Damine-only seller filter."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from nnos.channels.band.shell_band.band_winner_mention import RawBandComment, _is_seller_comment
from nnos.intelligence.band_market_parser import evaluate_band_sale_signal
from nnos.services.band_settlement_service import extract_winner_nickname

_KST = timezone(timedelta(hours=9))


def test_any_mention_is_absolute_confirmed_winner_even_before_2100() -> None:
    now_before_close = datetime(2026, 12, 16, 14, 0, tzinfo=_KST)

    s1 = evaluate_band_sale_signal(
        ["@소품정리"],
        comment_count=1,
        list_price_krw=15_000,
        posted_at="2026-12-16T10:00:00+09:00",
        now_kst=now_before_close,
    )
    assert s1.is_sold is True
    assert s1.status_label == "낙찰 확정"
    assert s1.sold_price_krw == 15_000

    s2 = evaluate_band_sale_signal(
        ["@소품정리 12,000 낙찰"],
        comment_count=1,
        list_price_krw=5_000,
        posted_at="2026-12-16T10:00:00+09:00",
        now_kst=now_before_close,
    )
    assert s2.is_sold is True
    assert s2.sold_price_krw == 12_000


def test_extract_winner_nickname_from_bare_mention() -> None:
    assert extract_winner_nickname("@소품정리") == "소품정리"
    assert extract_winner_nickname("@소품정리 낙찰 축하드립니다") == "소품정리"


def test_only_damine_is_seller_comment() -> None:
    cust = RawBandComment(author="소품정리", body="11", is_seller_account=True)
    assert _is_seller_comment(cust, set()) is False

    leader = RawBandComment(author="다미네옷가게", body="@소품정리 11", is_seller_account=False)
    assert _is_seller_comment(leader, set()) is True
