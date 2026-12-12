"""PR-30.0B1: inventory matrix/liquidation ledger repository ownership."""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.hud.views.cashflow_liquidation_view import CashflowLiquidationView
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork

_REPO_ROOT = Path(__file__).resolve().parents[2]
_VIEW_SOURCES = (
    _REPO_ROOT / "src/nnos/hud/views/inventory_matrix_view.py",
    _REPO_ROOT / "src/nnos/hud/views/cashflow_liquidation_view.py",
)


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-0b1-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "pr-30-0b1.sqlite3")
    yield db
    db.close()


def _create_sku(
    ledger_db: LedgerDatabase,
    suffix: str,
    *,
    state: SkuState = SkuState.LISTED,
    sold_channel: str | None = None,
    sold_price: int | None = None,
    sold_at: str | None = None,
    sold_reference_url: str | None = None,
    title: str | None = None,
) -> str:
    sku = LedgerUnitOfWork(ledger_db).register_sku(
        sku_code=f"NN-PR300B1-{suffix}",
        content_uid=f"pr-300-0b1-content-{suffix}",
        title=title or f"PR30 상품 {suffix}",
        brand="테스트브랜드",
        size="M",
        category="자켓",
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=30_000,
    )
    with ledger_db.write_transaction() as conn:
        conn.execute(
            """
            UPDATE skus
            SET state = ?, sold_channel = ?, final_sold_price = ?, sold_at = ?,
                sold_reference_url = ?
            WHERE sku_id = ?;
            """,
            (
                state.value,
                sold_channel,
                sold_price,
                sold_at,
                sold_reference_url,
                sku.sku_id,
            ),
        )
    return sku.sku_id


def _add_listing(
    ledger_db: LedgerDatabase,
    sku_id: str,
    *,
    pid: str,
    status: ListingStatus,
    channel: ChannelCode = ChannelCode.BUNJANG,
    remote_url: str | None = None,
    price: int = 25_000,
) -> None:
    ListingRepository(ledger_db).create_listing(
        sku_id=sku_id,
        channel_code=channel,
        account_id="default",
        remote_listing_id=pid,
        remote_url=remote_url,
        listed_price_krw=price,
        listing_status=status,
    )


def _insert_band_post(
    ledger_db: LedgerDatabase,
    *,
    post_uid: str,
    post_url: str,
    posted_at: str,
    body_text: str = "테스트브랜드 자켓\n판매합니다",
    is_own_post: int = 1,
    list_price_krw: int = 12_000,
    sold_price_krw: int | None = None,
    is_sold: int = 0,
    unsold_reason: str = "",
) -> None:
    with ledger_db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO band_market_posts (
                post_uid, band_id, account_id, is_own_post, post_url, posted_at,
                body_text, brand, size, gender_target, category, list_price_krw,
                comment_count, comments_summary, is_sold, sold_price_krw,
                unsold_reason, scraped_at
            ) VALUES (?, '123', 'default', ?, ?, ?, ?, '테스트브랜드', 'M',
                      'UNISEX', '자켓', ?, 1, ?, ?, ?, ?, ?);
            """,
            (
                post_uid,
                is_own_post,
                post_url,
                posted_at,
                body_text,
                list_price_krw,
                "5",
                is_sold,
                sold_price_krw,
                unsold_reason,
                posted_at,
            ),
        )


def test_list_sold_reconcile_rows_preserves_union_and_reconcile_codes(
    ledger_db: LedgerDatabase,
) -> None:
    band_active_id = _create_sku(
        ledger_db,
        "BAND-ACTIVE",
        state=SkuState.SOLD,
        sold_channel="band",
        sold_price=20_000,
        sold_at="2026-12-10T10:00:00+09:00",
    )
    band_hidden_id = _create_sku(
        ledger_db,
        "BAND-HIDDEN",
        state=SkuState.SOLD,
        sold_channel="band",
        sold_price=10_000,
        sold_at="2026-12-11T10:00:00+09:00",
    )
    bunjang_sold_id = _create_sku(
        ledger_db,
        "BUNJANG-SOLD",
        state=SkuState.SOLD,
        sold_channel="bunjang",
        sold_price=30_000,
        sold_at="2026-12-09T10:00:00+09:00",
    )
    hidden_unsold_id = _create_sku(ledger_db, "HIDDEN-UNSOLD")
    _add_listing(
        ledger_db, band_active_id, pid="pid-band-active", status=ListingStatus.ACTIVE
    )
    _add_listing(
        ledger_db, band_hidden_id, pid="pid-band-hidden", status=ListingStatus.DELISTED
    )
    _add_listing(
        ledger_db, bunjang_sold_id, pid="pid-bunjang-sold", status=ListingStatus.DELISTED
    )
    _add_listing(
        ledger_db,
        hidden_unsold_id,
        pid="pid-hidden-unsold",
        status=ListingStatus.DELISTED,
    )
    _insert_band_post(
        ledger_db,
        post_uid="solo-reconcile",
        post_url="https://www.band.us/band/123/post/solo-reconcile",
        posted_at="2026-12-12T10:00:00+09:00",
        body_text="밴드 단독 자켓\n판매완료",
        sold_price_krw=7_500,
        is_sold=1,
        unsold_reason="CONFIRMED_BAND_ONLY",
    )

    rows = InventoryMatrixRepository(ledger_db).list_sold_reconcile_rows()

    sku_rows = {row["sku_id"]: row for row in rows if row["sku_id"]}
    assert set(sku_rows) == {
        band_active_id,
        band_hidden_id,
        bunjang_sold_id,
        hidden_unsold_id,
    }
    assert sku_rows[band_active_id]["reconcile_code"] == "BAND_SOLD_BJ_ACTIVE"
    assert sku_rows[band_active_id]["sales_platform"] == "네이버밴드"
    assert sku_rows[band_active_id]["bunjang_status"] == "ACTIVE"
    assert sku_rows[band_active_id]["bunjang_listed_price_krw"] == 25_000
    assert sku_rows[band_active_id]["bunjang_hidden"] is False
    assert sku_rows[band_hidden_id]["reconcile_code"] == "OK_BAND_HIDDEN"
    assert sku_rows[band_hidden_id]["bunjang_hidden"] is True
    assert sku_rows[bunjang_sold_id]["reconcile_code"] == "OK_BJ_SOLD"
    assert sku_rows[bunjang_sold_id]["sales_platform_key"] == "bunjang"
    assert sku_rows[hidden_unsold_id]["reconcile_code"] == "BJ_HIDDEN_UNSOLD"
    assert sku_rows[hidden_unsold_id]["is_sold"] is False
    assert sku_rows[hidden_unsold_id]["final_sold_price"] is None

    band_only_rows = [
        row for row in rows if row["reconcile_code"] == "OK_BAND_ONLY"
    ]
    assert len(band_only_rows) == 1
    band_only = band_only_rows[0]
    assert band_only["title"] == "밴드 단독 자켓"
    assert band_only["final_sold_price"] == 7_500
    assert band_only["sold_at"] == "2026-12-12T10:00:00+09:00"
    assert band_only["post_url"] == "https://www.band.us/band/123/post/solo-reconcile"
    assert band_only["bunjang_hidden"] is False


def test_confirmed_band_sales_by_url_merges_sku_and_listing_sources(
    ledger_db: LedgerDatabase,
) -> None:
    sku_url = "https://www.band.us/band/123/post/from-sku#comment"
    listing_url = "https://www.band.us/band/123/post/from-listing/"
    from_sku_id = _create_sku(
        ledger_db,
        "CONFIRMED-SKU",
        state=SkuState.SOLD,
        sold_channel="band",
        sold_price=14_500,
        sold_at="2026-12-11T13:00:00+09:00",
        sold_reference_url=sku_url,
        title="SKU 영구 매칭 상품",
    )
    from_listing_id = _create_sku(
        ledger_db,
        "CONFIRMED-LISTING",
        state=SkuState.SOLD,
        sold_channel="band",
        sold_price=9_000,
        sold_at="2026-12-12T13:00:00+09:00",
        title="리스팅 영구 매칭 상품",
    )
    bunjang_id = _create_sku(
        ledger_db,
        "CONFIRMED-BUNJANG",
        state=SkuState.SOLD,
        sold_channel="bunjang",
        sold_price=20_000,
        sold_at="2026-12-13T13:00:00+09:00",
        sold_reference_url="https://www.band.us/band/123/post/bunjang",
    )
    _add_listing(
        ledger_db,
        from_listing_id,
        pid="band-pid-1",
        status=ListingStatus.SOLD_HERE,
        channel=ChannelCode.BAND,
        remote_url=listing_url,
    )

    confirmed = InventoryMatrixRepository(ledger_db).confirmed_band_sales_by_url()

    assert bunjang_id not in {
        value["sku_id"] for value in confirmed.values()
    }
    assert set(confirmed) == {
        "https://www.band.us/band/123/post/from-sku",
        "https://www.band.us/band/123/post/from-listing",
    }
    assert confirmed["https://www.band.us/band/123/post/from-sku"] == {
        "sku_id": from_sku_id,
        "title": "SKU 영구 매칭 상품",
        "final_sold_price": 14_500,
        "sold_reference_url": sku_url,
        "sold_at": "2026-12-11T13:00:00+09:00",
    }
    listing_match = confirmed["https://www.band.us/band/123/post/from-listing"]
    assert listing_match["sku_id"] == from_listing_id
    assert listing_match["final_sold_price"] == 9_000
    assert listing_match["sold_reference_url"] == listing_url


def test_load_band_scan_rows_limits_to_own_posts_and_open_skus(
    ledger_db: LedgerDatabase,
) -> None:
    open_sku_id = _create_sku(ledger_db, "OPEN")
    sold_sku_id = _create_sku(
        ledger_db,
        "SOLD",
        state=SkuState.SOLD,
        sold_channel="band",
        sold_price=10_000,
        sold_at="2026-12-11T10:00:00+09:00",
    )
    _insert_band_post(
        ledger_db,
        post_uid="own-post",
        post_url="https://www.band.us/band/123/post/own",
        posted_at="2026-12-12T10:00:00+09:00",
        body_text="내 게시글 자켓\n판매합니다",
        list_price_krw=18_000,
    )
    _insert_band_post(
        ledger_db,
        post_uid="other-post",
        post_url="https://www.band.us/band/123/post/other",
        posted_at="2026-12-13T10:00:00+09:00",
        is_own_post=0,
    )

    scan = InventoryMatrixRepository(ledger_db).load_band_scan_rows()

    assert [post.post_uid for post in scan.posts] == ["own-post"]
    post = scan.posts[0]
    assert post.post_url == "https://www.band.us/band/123/post/own"
    assert post.account_id == "default"
    assert post.body_text == "내 게시글 자켓\n판매합니다"
    assert post.brand == "테스트브랜드"
    assert post.size == "M"
    assert post.list_price_krw == 18_000
    assert post.comment_count == 1
    assert post.comments_summary == "5"
    assert post.is_sold == 0
    assert post.sold_price_krw is None
    assert post.unsold_reason == ""
    assert post.posted_at == "2026-12-12T10:00:00+09:00"

    assert [sku.sku_id for sku in scan.skus] == [open_sku_id]
    assert scan.skus[0].title == "PR30 상품 OPEN"
    assert scan.skus[0].brand == "테스트브랜드"
    assert scan.skus[0].size == "M"
    assert sold_sku_id not in {sku.sku_id for sku in scan.skus}


def test_confirm_band_solo_sales_updates_status_and_price(
    ledger_db: LedgerDatabase,
) -> None:
    priced_url = "https://www.band.us/band/123/post/priced"
    fallback_url = "https://www.band.us/band/123/post/fallback"
    _insert_band_post(
        ledger_db,
        post_uid="solo-priced",
        post_url=priced_url,
        posted_at="2026-12-12T10:00:00+09:00",
        list_price_krw=12_000,
    )
    _insert_band_post(
        ledger_db,
        post_uid="solo-fallback",
        post_url=fallback_url,
        posted_at="2026-12-12T11:00:00+09:00",
        list_price_krw=9_000,
    )

    applied = InventoryMatrixRepository(ledger_db).confirm_band_solo_sales(
        [(priced_url, 7_000), (fallback_url, 0)]
    )

    assert applied == 2
    with ledger_db.read_connection() as conn:
        rows = {
            row["post_url"]: row
            for row in conn.execute(
                """
                SELECT post_url, is_sold, sold_price_krw, unsold_reason
                FROM band_market_posts
                ORDER BY post_url;
                """
            ).fetchall()
        }
    assert rows[priced_url]["is_sold"] == 1
    assert rows[priced_url]["sold_price_krw"] == 7_000
    assert rows[priced_url]["unsold_reason"] == "CONFIRMED_BAND_ONLY"
    assert rows[fallback_url]["is_sold"] == 1
    assert rows[fallback_url]["sold_price_krw"] == 9_000
    assert rows[fallback_url]["unsold_reason"] == "CONFIRMED_BAND_ONLY"


def test_band_daily_last_succeeded_at_reads_scheduler_checkpoint(
    ledger_db: LedgerDatabase,
) -> None:
    repository = InventoryMatrixRepository(ledger_db)
    assert repository.get_band_daily_last_succeeded_at() == ""

    CheckpointRepository(ledger_db).upsert_checkpoint(
        "band_daily_sync_2130",
        last_succeeded_at="2026-12-12T21:30:00+09:00",
    )

    assert (
        repository.get_band_daily_last_succeeded_at()
        == "2026-12-12T21:30:00+09:00"
    )


def test_cashflow_view_renders_badge_from_repository(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    CheckpointRepository(ledger_db).upsert_checkpoint(
        "band_daily_sync_2130",
        last_succeeded_at="2026-12-12T21:30:00+09:00",
    )

    view = CashflowLiquidationView(ledger_db)
    try:
        assert view.band_daily_badge.text() == "최근 완료: 2026-12-12 21:30"
    finally:
        view.close()
    _ = qapp


@pytest.mark.parametrize(
    "source_path",
    _VIEW_SOURCES,
    ids=("inventory_matrix_view", "cashflow_liquidation_view"),
)
def test_views_never_open_ledger_connections_or_execute_sql(
    source_path: Path,
) -> None:
    source = source_path.read_text(encoding="utf-8")

    assert "read_connection(" not in source
    assert "write_transaction(" not in source
    assert ".execute(" not in source
