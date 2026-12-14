"""PR-61: Exclude DELISTED listings from UNLISTED and hard-delete DRAFT-only SKUs."""

from __future__ import annotations

from pathlib import Path

from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.studio_workspace_repo import StudioWorkspaceRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr61.sqlite3")
    db.migrate()
    return db


def test_delisted_and_historical_listings_never_leak_into_unlisted(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    workspace = StudioWorkspaceRepository(db)
    uow = LedgerUnitOfWork(db)

    # 1. Truly brand-new unlisted SKU -> MUST appear
    fresh = skus.create_sku(
        sku_code="NN-FRESH-1",
        content_uid="uid-fresh-1",
        title="[L] 신규 미등록 패딩",
        state=SkuState.PHOTOGRAPHED,
    )

    # 2. Interrupted upload with ONLY unpublished DRAFT row -> MUST appear & hard-delete cleanly
    interrupted = skus.create_sku(
        sku_code="NN-DRAFT-ONLY",
        content_uid="uid-draft-only",
        title="[M] 중지된 미업로드 초안 상품",
        state=SkuState.ANALYZED,
    )
    listings.create_listing(
        sku_id=interrupted.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=10_000,
        listing_status=ListingStatus.DRAFT,
    )

    # 3. Historical DELISTED item -> MUST NOT leak into UNLISTED!
    delisted = skus.create_sku(
        sku_code="NN-OLD-DELISTED",
        content_uid="uid-old-delisted",
        title="[L] ZARA 과거 내림 패딩",
        state=SkuState.ANALYZED,
    )
    listings.create_listing(
        sku_id=delisted.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=28_000,
        listing_status=ListingStatus.DELISTED,
        remote_listing_id="458800099",
    )

    # 4. Historical DELIST_QUEUED item -> MUST NOT leak into UNLISTED!
    delist_queued = skus.create_sku(
        sku_code="NN-OLD-DQ",
        content_uid="uid-old-dq",
        title="[130] MLB 과거 내림대기 상품",
        state=SkuState.ANALYZED,
    )
    listings.create_listing(
        sku_id=delist_queued.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=10_000,
        listing_status=ListingStatus.DELIST_QUEUED,
        remote_listing_id="458800100",
    )

    unlisted_ids = {sku.sku_id for sku in workspace.load_workspace("UNLISTED").skus}
    assert fresh.sku_id in unlisted_ids
    assert interrupted.sku_id in unlisted_ids
    assert delisted.sku_id not in unlisted_ids
    assert delist_queued.sku_id not in unlisted_ids

    # Unpublished DRAFT-only SKU does NOT count as "등록 완료" and hard-deletes cleanly!
    assert workspace.sku_has_listing(interrupted.sku_id) is False
    assert workspace.sku_has_listing(delisted.sku_id) is True
    outcome = uow.delete_or_liquidate_sku(
        interrupted.sku_id,
        actor="test",
        reason="remove aborted draft",
    )
    assert outcome == "deleted"
    assert skus.get_sku(interrupted.sku_id) is None
    db.close()
