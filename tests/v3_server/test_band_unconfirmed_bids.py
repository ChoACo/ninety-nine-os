"""Tests for unconfirmed Band bids (no @mention) & comment-free ledger confirmation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mobile_band_repo import (
    extract_last_commenter_nickname,
    read_band_monitor_snapshot,
    resolve_unconfirmed_band_post,
)

KST = timezone(timedelta(hours=9))


def test_extract_last_commenter_nickname_without_mention() -> None:
    assert extract_last_commenter_nickname("김철수: 15") == "김철수"
    assert extract_last_commenter_nickname("영희 저요 12월 10일 답글") == "영희"
    assert extract_last_commenter_nickname("15") == ""
    assert extract_last_commenter_nickname("@박민수 20") == "박민수"


def test_unconfirmed_band_posts_separated_and_resolved_without_comment(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "band_unconf.sqlite3")
    repo = BandLedgerRepository(db)
    old_ts = (datetime.now(KST) - timedelta(days=5)).isoformat(timespec="seconds")

    repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="pid-unconf-1",
                post_uid="uid-unconf-1",
                post_url="https://band.us/band/1/post/101",
                title="Nike Windbreaker",
                list_price_krw=25000,
                sold_price_krw=25000,
                post_status="BID_CANDIDATE",
                comment_count=1,
                winning_comment="김철수: 저요",
                comments_summary="김철수: 저요",
                posted_at=old_ts,
            ),
            BandLedgerPost(
                band_pid="pid-unconf-2",
                post_uid="uid-unconf-2",
                post_url="https://band.us/band/1/post/102",
                title="Adidas Track Top",
                list_price_krw=18000,
                sold_price_krw=18000,
                post_status="BID_CANDIDATE",
                comment_count=1,
                winning_comment="18",
                comments_summary="18",
                posted_at=old_ts,
            ),
        ]
    )

    snap = read_band_monitor_snapshot(db, store_id="ninety_nine")
    assert snap["counts"]["active"] == 0
    assert snap["counts"]["unconfirmed"] == 2
    assert len(snap["unconfirmed_posts"]) == 2
    by_pid = {item["band_pid"]: item for item in snap["unconfirmed_posts"]}
    assert by_pid["pid-unconf-1"]["buyer_nickname"] == "김철수"
    assert by_pid["pid-unconf-2"]["buyer_nickname"] == ""

    with pytest.raises(ValueError):
        resolve_unconfirmed_band_post(db, band_pid="pid-unconf-2", action="confirm")

    res_ok = resolve_unconfirmed_band_post(
        db,
        band_pid="pid-unconf-1",
        action="confirm",
        buyer_nickname="김철수",
        sold_price_krw=25000,
    )
    assert res_ok["post_status"] == "SOLD"
    assert res_ok["comment_posted"] is False
    assert res_ok["buyer_nickname"] == "김철수"

    res_cancel = resolve_unconfirmed_band_post(db, band_pid="pid-unconf-2", action="cancel")
    assert res_cancel["post_status"] == "DISMISSED"
    assert res_cancel["comment_posted"] is False

    # Re-scanning with same comment_count must preserve DISMISSED
    repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="pid-unconf-2",
                post_uid="uid-unconf-2",
                post_url="https://band.us/band/1/post/102",
                title="Adidas Track Top",
                list_price_krw=18000,
                sold_price_krw=18000,
                post_status="BID_CANDIDATE",
                comment_count=1,
                winning_comment="18",
                comments_summary="18",
                posted_at=old_ts,
            )
        ]
    )
    snap2 = read_band_monitor_snapshot(db, store_id="ninety_nine")
    assert snap2["counts"]["unconfirmed"] == 0
    assert snap2["counts"]["sold_14d"] == 1
    assert snap2["sold_posts"][0]["buyer_nickname"] == "김철수"
    db.close()
