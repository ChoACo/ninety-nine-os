"""Mock unit tests for Band comment fallback, inventory counts, Bunjang sync, and Band active."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.intelligence.band_market_learner import BandHistoryCollector, BandMarketPost
from nnos.intelligence.band_market_parser import parse_post_detail_comments
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mobile_band_repo import read_band_monitor_snapshot
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine

KST = timezone(timedelta(hours=9))


def test_parse_post_detail_comments_extracts_dcommentview_and_enrich_fallback(
    tmp_path: Path,
) -> None:
    html = """
    <div data-viewname="DCommentListCollectionView">
      <div data-viewname="DCommentView">
        <a class="name">홍길동</a>
        <div class="txt">저요 구매합니다</div>
        <time>10분 전</time>
      </div>
    </div>
    """
    cnt, comments, sig = parse_post_detail_comments(
        html,
        list_price_krw=20000,
        posted_at="2026-12-10T10:00:00+09:00",
    )
    assert cnt >= 1
    assert any("홍길동" in c for c in comments)
    assert sig.status_label == "입찰 후보"

    db = LedgerDatabase(tmp_path / "enrich.sqlite3")
    collector = BandHistoryCollector(db)
    post = BandMarketPost(
        post_uid="https://band.us/band/1/post/501",
        post_url="https://band.us/band/1/post/501",
        posted_at="2026-12-10T10:00:00+09:00",
        band_id="1",
        account_id="default",
        is_own_post=1,
        body_text="빈티지 자켓\n25000",
        brand="NIKE",
        size="L",
        gender_target="MEN",
        category="OUTER",
        list_price_krw=25000,
        comment_count=1,
        read_count=10,
        author_name="나인티나인",
        photo_urls=(),
        feature_tags=(),
        comments_summary="",
        is_sold=0,
        sold_price_krw=None,
        thumbnail_path="",
        scraped_at="2026-12-17T09:00:00+09:00",
    )
    seen = {post.post_uid: post}
    detail_html = """
    <div data-viewname="DCommentListCollectionView">
      <div data-viewname="DCommentView">
        <a class="name">나인티나인</a>
        <div class="txt">@김철수 25</div>
        <time>1분 전</time>
      </div>
    </div>
    """

    class _FakePage:
        def goto(self, url, **kwargs):
            pass

        def wait_for_timeout(self, ms):
            pass

        def evaluate(self, script):
            return 0

        def content(self):
            return detail_html

    enriched = collector._enrich_posts_via_direct_url(
        _FakePage(), account_id="default", seen=seen
    )
    db.close()
    assert enriched == 1
    assert seen[post.post_uid].is_sold == 1
    assert "@김철수" in seen[post.post_uid].comments_summary


def test_inventory_catalog_full_counts_and_no_fake_band_only(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "inv.sqlite3")
    now_iso = datetime.now(KST).isoformat(timespec="seconds")
    with db.write_transaction() as conn:
        for i in range(1, 5):
            conn.execute(
                """
                INSERT INTO skus (
                    sku_id, sku_code, content_uid, title, brand, category, state,
                    base_list_price_krw, sourcing_cost_krw, attributes_json, sourced_at, updated_at
                ) VALUES (?, ?, ?, ?, 'NIKE', 'TOP', 'LISTED', 20000, 5000, '{}', ?, ?);
                """,
                (f"sku-{i}", f"NN-{i}", f"uid-{i}", f"Item {i}", now_iso, now_iso),
            )
        # sku-1: Bunjang ACTIVE + Band ACTIVE -> BOTH
        # sku-2: Bunjang ACTIVE only -> BUNJANG_ONLY
        # sku-3: Bunjang ACTIVE + Band SOLD_HERE -> BUNJANG_ONLY (not BOTH!)
        # sku-4: No Bunjang + historical Band exposure_count=3 -> UNLISTED (not fake BAND_ONLY!)
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id, remote_listing_id,
                remote_url, listing_status, listed_price_krw, channel_payload_json, updated_at
            ) VALUES
                ('bj-1', 'sku-1', 'bunjang', 'default', '101', '', 'ACTIVE', 20000, '{}', ?),
                ('bd-1', 'sku-1', 'band', 'default', 'b1', 'https://band.us/p/1',
                 'ACTIVE', 20000, '{}', ?),
                ('bj-2', 'sku-2', 'bunjang', 'default', '102', '', 'ACTIVE', 20000, '{}', ?),
                ('bj-3', 'sku-3', 'bunjang', 'default', '103', '', 'ACTIVE', 20000, '{}', ?),
                ('bd-3', 'sku-3', 'band', 'default', 'b3', 'https://band.us/p/3',
                 'SOLD_HERE', 20000, '{}', ?);
            """,
            (now_iso, now_iso, now_iso, now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO band_rotation_state (
                sku_id, exposure_count, rotation_status, updated_at
            ) VALUES ('sku-4', 3, 'PAUSED', ?);
            """,
            (now_iso,),
        )

    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.RLock()
    daemon._runtimes = {"ninety_nine": SimpleNamespace(db=db)}

    res = daemon.get_inventory_catalog("ninety_nine", state="ACTIVE", limit=2)
    db.close()

    assert len(res["items"]) == 2
    assert res["counts"]["channel_all"] == 4
    assert res["counts"]["both"] == 1
    assert res["counts"]["bunjang_only"] == 2
    assert res["counts"]["band_only"] == 0
    assert res["counts"]["unlisted"] == 1


def test_bunjang_sold_sync_calls_live_listings_and_band_snapshot_dedupes(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "sync_band.sqlite3")
    now_iso = datetime.now(KST).isoformat(timespec="seconds")
    calls: list[str] = []
    rt = SimpleNamespace(
        run_bunjang_sync_sold=lambda: calls.append("sold") or {"newly_sold_count": 0},
        sync_bunjang_live_listings=lambda: calls.append("live")
        or {"visible_count": 5, "hidden_count": 2, "sold_detected_count": 1},
    )
    engine = AutonomousClockworkEngine(db, runtime=rt, store_profile_id="ninety_nine")
    st, summary, mutated = engine._dispatch_gear("bunjang_sold_sync")
    assert st == "OK"
    assert mutated is True
    assert calls == ["sold", "live"]
    assert "실시간(노출 5/숨김 2/판매감지 1)" in summary

    # Test Band active_posts excludes SOLD SKUs and older duplicate rotation posts
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, title, brand, category, state,
                base_list_price_krw, sourcing_cost_krw, final_sold_price, sold_channel,
                attributes_json, sourced_at, updated_at
            ) VALUES
                ('sku-live', 'NN-L', 'uid-l', 'Live Jacket', 'NIKE', 'OUTER',
                 'LISTED', 30000, 5000, NULL, NULL, '{}', ?, ?),
                ('sku-sold', 'NN-S', 'uid-s', 'Sold Jacket', 'NIKE', 'OUTER',
                 'SOLD', 30000, 5000, 30000, 'bunjang', '{}', ?, ?);
            """,
            (now_iso, now_iso, now_iso, now_iso),
        )

    BandLedgerRepository(db).upsert_posts(
        [
            BandLedgerPost(
                band_pid="p-old",
                post_uid="u-old",
                post_url="https://band.us/band/1/post/1",
                title="Live Jacket",
                post_status="ACTIVE",
                posted_at="2026-12-10T10:00:00+09:00",
            ),
            BandLedgerPost(
                band_pid="p-new",
                post_uid="u-new",
                post_url="https://band.us/band/1/post/2",
                title="Live Jacket",
                post_status="ACTIVE",
                posted_at="2026-12-16T10:00:00+09:00",
            ),
            BandLedgerPost(
                band_pid="p-sold",
                post_uid="u-sold",
                post_url="https://band.us/band/1/post/3",
                title="Sold Jacket",
                post_status="ACTIVE",
                posted_at="2026-12-15T10:00:00+09:00",
            ),
        ]
    )
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO cross_channel_links (
                link_id, sku_id, channel_code, remote_pid, match_status, verified_at
            )
            VALUES
                ('lnk-1', 'sku-live', 'band', 'p-old', 'AUTO_HIGH', ?),
                ('lnk-2', 'sku-live', 'band', 'p-new', 'AUTO_HIGH', ?),
                ('lnk-3', 'sku-sold', 'band', 'p-sold', 'AUTO_HIGH', ?);
            """,
            (now_iso, now_iso, now_iso),
        )

    snap = read_band_monitor_snapshot(db, store_id="ninety_nine")
    db.close()
    assert snap["counts"]["active"] == 1
    assert [p["band_pid"] for p in snap["active_posts"]] == ["p-new"]
