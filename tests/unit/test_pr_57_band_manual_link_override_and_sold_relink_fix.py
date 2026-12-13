"""Unit tests for PR-57: Band manual link/unlink precedence and SOLD re-link propagation."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from nnos.domain.entities import kst_now
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    SkuState,
)
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.band_rotation_queries import load_sold_or_unavailable_sku_ids
from nnos.services.cashflow_models import CashflowPolicy
from nnos.services.cashflow_service import CashflowService


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    return db


def _create_sku(
    db: LedgerDatabase,
    sku_id: str,
    *,
    title: str,
    state: SkuState = SkuState.LISTED,
    sold_reference_url: str | None = None,
) -> None:
    created = (kst_now() - timedelta(days=15)).isoformat()
    SkuRepository(db).create_sku(
        sku_id=sku_id,
        sku_code=sku_id.upper(),
        content_uid=f"uid_{sku_id}",
        state=state,
        title=title,
        brand="BEANPOLE",
        category="니트/스웨터",
        gender_target=GenderTarget.MEN,
        size="95",
        condition_grade="A",
        base_list_price_krw=27000,
        band_list_price_krw=8000,
        final_sold_price=10000 if state is SkuState.SOLD else None,
        sold_channel=ChannelCode.BAND if state is SkuState.SOLD else None,
        sold_reference_url=sold_reference_url,
        sourced_at=created,
    )


def test_unlink_clears_sku_id_and_detaches_stale_sold_reference_url(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    post_url = "https://band.us/band/72376285/post/104525"
    band_pid = "72376285_104525"

    _create_sku(
        db,
        "sku_wrong",
        title="[95] 빈폴 단색 그레이 니트",
        state=SkuState.SOLD,
        sold_reference_url=post_url,
    )
    ListingRepository(db).create_listing(
        sku_id="sku_wrong",
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=10000,
        listing_status=ListingStatus.SOLD_HERE,
        remote_listing_id=band_pid,
        remote_url=post_url,
    )
    repo = BandLedgerRepository(db)
    repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid=band_pid,
                post_uid="uid_104525",
                account_id="default",
                post_url=post_url,
                title="[95] BEANPOLE 빈폴 니트 스웨터 다이아몬드 패턴 블록 배색",
                post_status="SOLD",
                list_price_krw=8000,
                sold_price_krw=10000,
                posted_at="2026-12-10T10:00:00+09:00",
            )
        ]
    )
    repo.upsert_cross_link(
        sku_id="sku_wrong",
        channel_code="band",
        remote_pid=band_pid,
        account_id="default",
        remote_url=post_url,
        match_status="CONFIRMED",
        confidence=1.0,
        match_rationale="판매확정 (영구 매칭)",
    )

    # Before unlink: confirmed_band_sales_by_url points to sku_wrong
    confirmed_before = InventoryMatrixRepository(db).confirmed_band_sales_by_url()
    assert post_url in confirmed_before
    assert confirmed_before[post_url]["sku_id"] == "sku_wrong"

    # Unlink -> clears cross_channel_links.sku_id, skus.sold_reference_url, and stale Band listing
    repo.unlink_cross_link(band_pid)

    with db.read_connection() as conn:
        link_row = conn.execute(
            "SELECT sku_id, match_status FROM cross_channel_links "
            "WHERE channel_code = 'band' AND remote_pid = ?;",
            (band_pid,),
        ).fetchone()
    assert link_row is not None
    assert link_row["match_status"] == "UNLINKED"
    post_after = repo.get_post(band_pid)
    assert post_after is not None
    assert post_after.linked_sku_id == ""
    assert post_after.link_status in {"", "UNLINKED"}

    confirmed_after = InventoryMatrixRepository(db).confirmed_band_sales_by_url()
    assert post_url not in confirmed_after


def test_manual_relink_on_sold_band_post_detaches_wrong_sku_and_blocks_real_sku_from_rotation(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    post_url = "https://band.us/band/72376285/post/104525"
    band_pid = "72376285_104525"

    # Wrong SKU was previously marked SOLD with post_url
    _create_sku(
        db,
        "sku_wrong",
        title="[95] 빈폴 단색 그레이 니트",
        state=SkuState.SOLD,
        sold_reference_url=post_url,
    )
    ListingRepository(db).create_listing(
        sku_id="sku_wrong",
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=10000,
        listing_status=ListingStatus.SOLD_HERE,
        remote_listing_id=band_pid,
        remote_url=post_url,
    )

    # Real sold sweater is still LISTED with an existing ACTIVE Band listing and ELIGIBLE rotation
    _create_sku(
        db,
        "sku_real_458191419",
        title="[95] BEANPOLE 빈폴 다이아몬드 패턴 블록 니트 스웨터",
        state=SkuState.LISTED,
    )
    ListingRepository(db).create_listing(
        sku_id="sku_real_458191419",
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=8000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id=band_pid,
        remote_url=post_url,
    )
    BandRotationRepository(db).create_rotation(
        "sku_real_458191419",
        rotation_status=BandRotationStatus.ELIGIBLE,
        exposure_count=1,
        last_posted_at="2026-12-01T10:00:00+09:00",
    )

    # Another unsold healthy SKU that MUST remain in rotation
    _create_sku(db, "sku_healthy", title="[100] Polo 셔츠", state=SkuState.LISTED)

    repo = BandLedgerRepository(db)
    repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid=band_pid,
                post_uid="uid_104525",
                account_id="default",
                post_url=post_url,
                title="[95] BEANPOLE 빈폴 니트 스웨터 다이아몬드 패턴 블록 배색",
                post_status="SOLD",
                list_price_krw=8000,
                sold_price_krw=10000,
                posted_at="2026-12-10T10:00:00+09:00",
            )
        ]
    )

    # User manually links post 104525 -> sku_real_458191419
    repo.set_manual_cross_link(band_pid, "sku_real_458191419")

    # 1) Wrong SKU detached from confirmed_band_sales_by_url; real SKU now has SOLD_HERE listing
    confirmed = InventoryMatrixRepository(db).confirmed_band_sales_by_url()
    assert confirmed[post_url]["sku_id"] == "sku_real_458191419"

    # 2) Existing ACTIVE Band listing on sku_real_458191419 upgraded to SOLD_HERE
    real_listings = ListingRepository(db).list_for_sku("sku_real_458191419")
    assert len(real_listings) == 1
    assert real_listings[0].listing_status is ListingStatus.SOLD_HERE

    # 3) Band rotation state upgraded to SOLD
    rot = BandRotationRepository(db).get_rotation("sku_real_458191419")
    assert rot is not None
    assert rot.rotation_status is BandRotationStatus.SOLD

    # 4) sku_real_458191419 is IMMEDIATELY excluded from Band rotation pool!
    service = CashflowService(db)
    pool = service.list_band_rotation_pool(CashflowPolicy(exclude_new_sourcing=False))
    assert {item.sku_id for item in pool} == {"sku_healthy"}


def test_sold_query_matches_by_url_even_when_pid_format_differs_and_ignores_unlinked(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    post_url = "https://band.us/band/72376285/post/104999"

    _create_sku(db, "sku_short_pid", title="[100] Short PID Match")
    _create_sku(db, "sku_unlinked", title="[100] Unlinked Item")

    repo = BandLedgerRepository(db)
    repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="72376285_104999",
                post_uid="uid_104999",
                account_id="default",
                post_url=post_url,
                title="[100] Sold Post",
                post_status="SOLD",
                list_price_krw=5000,
                sold_price_krw=5000,
                posted_at="2026-12-10T10:00:00+09:00",
            )
        ]
    )
    # Cross link stored with short PID "104999" instead of "72376285_104999", but matching URL
    repo.upsert_cross_link(
        sku_id="sku_short_pid",
        channel_code="band",
        remote_pid="104999",
        account_id="default",
        remote_url=post_url + "/",
        match_status="MANUAL",
        confidence=1.0,
        match_rationale="수동 1:1 연결",
    )
    # Unlinked row with stale sku_id should NOT taint sku_unlinked
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO cross_channel_links (
                link_id, sku_id, channel_code, remote_pid, account_id,
                remote_url, match_status, confidence, match_rationale, verified_at
            ) VALUES (?, ?, 'band', ?, 'default', ?, 'UNLINKED', 0.0, '수동 연결 해제', ?);
            """,
            (
                "xlnk_stale",
                "sku_unlinked",
                "72376285_104999",
                post_url,
                "2026-12-12T10:00:00+09:00",
            ),
        )

    sold_ids = load_sold_or_unavailable_sku_ids(db)
    assert "sku_short_pid" in sold_ids
    assert "sku_unlinked" not in sold_ids


def test_ui_precedence_and_confirm_button_guards() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "nnos" / "hud"

    band_tab_src = (root / "views" / "inventory_matrix_band_tab.py").read_text(
        encoding="utf-8"
    )
    assert 'if link_status == "UNLINKED":' in band_tab_src
    assert 'if link_status == "MANUAL"' in band_tab_src
    assert '"link_status": post.link_status' in band_tab_src

    dialog_src = (root / "widgets" / "band_product_dialog.py").read_text(
        encoding="utf-8"
    )
    assert 'if post.post_status == "SOLD" and linked_sku_unsold:' in dialog_src
    assert "연결 OS 판매확정 + 번장 숨김 (미반영)" in dialog_src
