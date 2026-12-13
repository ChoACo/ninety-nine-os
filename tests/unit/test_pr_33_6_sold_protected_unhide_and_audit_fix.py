"""Regression & safety tests for PR-33.6 (SOLD-protected unhide, Band reconcile, Audit UI fix)."""

from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.channels.base import MutationOutcome
from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.registry import ChannelRegistry
from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.hud.widgets.inventory_audit_dialog import InventoryAuditDialog
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.bunjang_service import BunjangServiceMixin


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


class _RecordingBunjangAdapter(BunjangAdapter):
    """Test double that records which listings were actually sent to remote unhide."""

    def __init__(self) -> None:
        super().__init__(account_id="default", transport=object())  # type: ignore[arg-type]
        self.received_listing_ids: list[str] = []

    def set_listings_hidden_batch(
        self,
        listings: Sequence[Any],
        *,
        hidden: bool,
        page_callback: Any = None,
    ) -> dict[str, MutationOutcome]:
        outcomes: dict[str, MutationOutcome] = {}
        for listing in listings:
            self.received_listing_ids.append(str(listing.sku_id))
            outcomes[listing.listing_id] = MutationOutcome(
                succeeded=True,
                verified=True,
                remote_listing_id=listing.remote_listing_id,
                detail="ok",
                metadata={"mutation_attempted": True, "remote_mutation_verified": True},
            )
        if callable(page_callback):
            page_callback(list(listings), outcomes)
        return outcomes


def test_unhide_batch_blocks_os_sold_band_sold_and_sale_outcome_skus(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "ledger_33_6.sqlite3")
    db.migrate()
    now_iso = kst_now_iso()

    skus = SkuRepository(db)
    listings = ListingRepository(db)
    band = BandLedgerRepository(db)

    # 1) OS SOLD + Bunjang DELISTED -> MUST stay hidden & SOLD
    s_os_sold = skus.create_sku(
        sku_code="OS-SOLD-1",
        content_uid="uid-os-sold-1",
        title="[L] 나이키 후드",
        brand="나이키",
        category="후드",
        size="L",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=35_000,
        state=SkuState.SOLD,
        final_sold_price=35_000,
        sold_channel=ChannelCode.BUNJANG,
        attributes={"bunjang_hidden": True},
    )
    listings.create_listing(
        sku_id=s_os_sold.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="500000001",
        remote_url="https://m.bunjang.co.kr/products/500000001",
        listed_price_krw=35_000,
        listing_status=ListingStatus.DELISTED,
    )

    # 2) OS LISTED + Bunjang DELISTED, but 1:1 linked Band post is SOLD -> MUST stay hidden
    s_band_sold = skus.create_sku(
        sku_code="BAND-SOLD-1",
        content_uid="uid-band-sold-1",
        title="[M] 폴로 니트",
        brand="폴로랄프로렌",
        category="니트",
        size="M",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=42_000,
        state=SkuState.LISTED,
        attributes={"bunjang_hidden": True},
    )
    listings.create_listing(
        sku_id=s_band_sold.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="500000002",
        remote_url="https://m.bunjang.co.kr/products/500000002",
        listed_price_krw=42_000,
        listing_status=ListingStatus.DELISTED,
    )
    band.upsert_posts(
        [
            BandLedgerPost(
                band_pid="7237_6001",
                post_uid="own:7237_6001",
                post_url="https://band.us/band/7237/post/6001",
                account_id="default",
                title="[M] 폴로 니트",
                brand="폴로랄프로렌",
                category="니트",
                size="M",
                list_price_krw=15_000,
                sold_price_krw=15_000,
                post_status="SOLD",
                posted_at=now_iso,
            ),
            BandLedgerPost(
                band_pid="7237_6002",
                post_uid="own:7237_6002",
                post_url="https://band.us/band/7237/post/6002",
                account_id="default",
                title="[S] 밴드 단독 판매 상품",
                brand="자라",
                category="원피스",
                size="S",
                list_price_krw=10_000,
                sold_price_krw=10_000,
                post_status="SOLD",
                posted_at=now_iso,
            ),
        ]
    )
    band.upsert_cross_link(
        sku_id=s_band_sold.sku_id,
        channel_code=ChannelCode.BAND.value,
        remote_pid="7237_6001",
        remote_url="https://band.us/band/7237/post/6001",
        match_status="MANUAL",
        confidence=1.0,
    )

    # 3) Mistakenly hidden unsold SKU -> SHOULD be unhidden cleanly
    s_unsold = skus.create_sku(
        sku_code="UNSOLD-HIDDEN-1",
        content_uid="uid-unsold-hidden-1",
        title="[XL] 스톤아일랜드 패딩",
        brand="스톤아일랜드",
        category="패딩",
        size="XL",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=280_000,
        state=SkuState.LISTED,
        attributes={"bunjang_hidden": True},
    )
    listings.create_listing(
        sku_id=s_unsold.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="500000003",
        remote_url="https://m.bunjang.co.kr/products/500000003",
        listed_price_krw=280_000,
        listing_status=ListingStatus.DELISTED,
    )

    # Check list_sold_reconcile_rows sees both linked & unlinked Band SOLD rows!
    reconcile_rows = InventoryMatrixRepository(db).list_sold_reconcile_rows()
    by_sku = {r["sku_id"]: r for r in reconcile_rows if r["sku_id"]}
    assert by_sku[s_band_sold.sku_id]["is_sold"] is True
    assert by_sku[s_band_sold.sku_id]["reconcile_code"] == "OK_BAND_HIDDEN"
    assert by_sku[s_unsold.sku_id]["is_sold"] is False
    assert by_sku[s_unsold.sku_id]["reconcile_code"] == "BJ_HIDDEN_UNSOLD"
    assert any(
        r["reconcile_code"] == "OK_BAND_ONLY" and "밴드 단독 판매 상품" in r["title"]
        for r in reconcile_rows
    )

    # Now attempt bulk unhide on ALL 3 SKUs at once
    registry = ChannelRegistry()
    adapter = _RecordingBunjangAdapter()
    registry.register(adapter)
    class _Harness(BunjangServiceMixin):
        def __init__(self, database: LedgerDatabase, reg: ChannelRegistry) -> None:
            self.db = database
            self.channel_registry = reg

        def _mark_bunjang_session_verified(self) -> None:
            return None

    service = _Harness(db, registry)

    res = service.set_bunjang_hidden_batch(
        [s_os_sold.sku_id, s_band_sold.sku_id, s_unsold.sku_id],
        hidden=False,
    )
    assert res["sold_protected_count"] == 2
    assert set(res["sold_protected_sku_ids"]) == {s_os_sold.sku_id, s_band_sold.sku_id}
    assert res["changed_count"] == 1
    assert res["changed_sku_ids"] == [s_unsold.sku_id]
    assert adapter.received_listing_ids == [s_unsold.sku_id]

    # Verify DB states: sold SKUs stayed DELISTED & hidden; unsold SKU became ACTIVE
    assert listings.list_for_sku(s_os_sold.sku_id)[0].listing_status == ListingStatus.DELISTED
    assert listings.list_for_sku(s_band_sold.sku_id)[0].listing_status == ListingStatus.DELISTED
    assert listings.list_for_sku(s_unsold.sku_id)[0].listing_status == ListingStatus.ACTIVE
    assert skus.get_sku(s_unsold.sku_id).attributes.get("bunjang_hidden") is False  # type: ignore[union-attr]
    assert skus.get_sku(s_os_sold.sku_id).state == SkuState.SOLD  # type: ignore[union-attr]
    db.close()


def test_audit_dialog_selection_passes_checked_kwarg_and_disables_zero_price_apply(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert qapp is not None
    db = LedgerDatabase(tmp_path / "ledger_audit_ui.sqlite3")
    db.migrate()
    skus = SkuRepository(db)
    sku = skus.create_sku(
        sku_code="META-ONLY-1",
        content_uid="uid-meta-only-1",
        title="[당일발송] 상의",
        brand="",
        category="상의",
        size="M",
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=15_000,
        state=SkuState.LISTED,
    )
    ListingRepository(db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="500000099",
        remote_url="https://m.bunjang.co.kr/products/500000099",
        listed_price_krw=15_000,
        listing_status=ListingStatus.ACTIVE,
    )

    # 1) Dialog disables apply_price_button when all findings are metadata-only (0 suggested prices)
    dlg = InventoryAuditDialog(db)
    assert dlg.apply_price_button.isEnabled() is False
    assert "(0건)" in dlg.apply_price_button.text()
    dlg.close()

    # 2) InventoryMatrixView._open_inventory_audit_dialog passes checked=True cleanly
    view = InventoryMatrixView(db)
    for _ in range(100):
        qapp.processEvents()
        if view._task is None and view.model.rows:
            break
        time.sleep(0.01)

    class _FakeAuditDialog:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.applied_price_count = 0
            self.selected_for_reanalysis = [sku.sku_id]

        def exec(self) -> int:
            return 1

    monkeypatch.setattr(
        "nnos.hud.widgets.inventory_audit_dialog.InventoryAuditDialog",
        _FakeAuditDialog,
    )
    view._open_inventory_audit_dialog()
    assert sku.sku_id in view.model.checked_sku_ids
    assert hasattr(view, "sold_reconcile_safe_unhide_all_button")
    assert hasattr(view, "sold_reconcile_import_bj_sold_button")
    view.close()
    db.close()


def test_pr_33_9_cross_page_selection_persists_across_pages_and_audit_transfer(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert qapp is not None
    db = LedgerDatabase(tmp_path / "ledger_cross_page.sqlite3")
    db.migrate()
    skus = SkuRepository(db)
    listings = ListingRepository(db)

    created_ids: list[str] = []
    for idx in range(60):
        sku = skus.create_sku(
            sku_code=f"PAGE-SKU-{idx:03d}",
            content_uid=f"uid-page-{idx:03d}",
            title=f"[L] 테스트 상품 {idx:03d}",
            brand="나이키",
            category="맨투맨",
            size="L",
            gender_target=GenderTarget.MEN,
            base_list_price_krw=20_000 + idx * 100,
            state=SkuState.LISTED,
        )
        listings.create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id=f"60000{idx:04d}",
            remote_url=f"https://m.bunjang.co.kr/products/60000{idx:04d}",
            listed_price_krw=20_000 + idx * 100,
            listing_status=ListingStatus.ACTIVE,
        )
        created_ids.append(sku.sku_id)

    view = InventoryMatrixView(db)
    for _ in range(100):
        qapp.processEvents()
        if view._task is None and len(view.model.rows) == 50:
            break
        time.sleep(0.01)

    assert len(view.model.rows) == 50

    # Transfer ALL 60 SKUs from InventoryAuditDialog (50 on page 1 + 10 on page 2)
    class _FakeAuditAll60:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.applied_price_count = 0
            self.selected_for_reanalysis = list(created_ids)

        def exec(self) -> int:
            return 1

    monkeypatch.setattr(
        "nnos.hud.widgets.inventory_audit_dialog.InventoryAuditDialog",
        _FakeAuditAll60,
    )
    view._open_inventory_audit_dialog()
    assert len(view.model.checked_sku_ids) == 60
    assert "선택 60벌 (현재 페이지 50벌)" in view.count_label.text()
    assert view.clear_selection_button.isEnabled()

    # Turn to page 2 -> all 60 selections MUST remain intact, and page 2's 10 rows are checked!
    view._go_to_page(2)
    for _ in range(100):
        qapp.processEvents()
        if view._task is None and len(view.model.rows) == 10:
            break
        time.sleep(0.01)

    assert len(view.model.rows) == 10
    assert len(view.model.checked_sku_ids) == 60
    assert "선택 60벌 (현재 페이지 10벌)" in view.count_label.text()

    # Clicking '✖ 선택 해제' clears all 60 selections across all pages
    view.clear_selection_button.click()
    assert view.model.checked_sku_ids == ()
    assert "선택 0벌" in view.count_label.text()
    assert not view.clear_selection_button.isEnabled()

    view.close()
    db.close()
