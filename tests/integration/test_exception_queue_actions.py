from __future__ import annotations

from conftest import create_exception_listing, create_sku
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QAbstractItemView, QListWidgetItem, QMessageBox

from nnos.domain.enums import ChannelCode, OutboxJobType, SkuState
from nnos.hud.app import MissionControlWindow
from nnos.hud.viewmodels.mission_control_vm import MissionControlViewModel
from nnos.hud.views.exception_queue import ExceptionQueueView
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def test_exception_queue_shows_empty_state_when_no_entries(qapp: object) -> None:
    view = ExceptionQueueView()
    view.show()
    view.bind(())
    qapp.processEvents()  # type: ignore[attr-defined]

    assert view.pages.currentWidget() is view.empty_state
    assert view.empty_state.isVisible()
    assert "현재 처리할 예외 항목이 없습니다" in view.empty_state.text()
    view.close()


def test_intake_screen_is_not_in_default_sidebar(qapp: object, ledger_db: object) -> None:
    window = MissionControlWindow(ledger_db)
    try:
        assert len(window.nav_buttons) == 6
        assert [button.text() for button in window.nav_buttons] == [
            "📊 관제 대시보드 ▾",
            "🎨 상품 작업실",
            "📦 통합 관리 ▸",
            "⚡ 번개장터 ▸",
            "🟢 네이버밴드 ▸",
            "⚙ 설정 · 로그인",
        ]
        assert not hasattr(window, "intake_nav_button")
        assert window.intake is not None
    finally:
        window.close()


def _select_entry(window: MissionControlWindow, item_id: str) -> QListWidgetItem:
    for index in range(window.exceptions.list_widget.count()):
        item = window.exceptions.list_widget.item(index)
        if item.data(256) == item_id:
            window.exceptions.list_widget.setCurrentItem(item)
            return item
    raise AssertionError(f"Exception item not found: {item_id}")


def test_manual_bid_price_confirmation_updates_ledger_and_removes_exception(
    qapp: object, ledger_db: object
) -> None:
    sku_id = create_sku(ledger_db, "BID", target_state=SkuState.LISTED)
    BandRotationRepository(ledger_db).create_rotation(
        sku_id,
        highest_bid_krw=18_000,
        winning_bidder_name="홍길동",
        winning_comment_text="18,000원 참여합니다",
        winning_post_url="https://band.us/post/1",
    )
    vm = MissionControlViewModel(ledger_db)
    window = MissionControlWindow(ledger_db, view_model=vm)
    try:
        snapshot = vm.read_snapshot()
        window._bind_snapshot(snapshot)
        _select_entry(window, f"bid:{sku_id}")
        window.exceptions.price_input.setValue(21_500)
        window.exceptions.confirm_bid_button.click()
        sold = SkuRepository(ledger_db).get_sku(sku_id)
        assert sold is not None
        assert sold.state == SkuState.SOLD
        assert sold.final_sold_price == 21_500
        assert sold.sold_channel == ChannelCode.BAND
        assert all(item.sku_id != sku_id for item in vm.read_snapshot().exceptions)
    finally:
        window.close()


def test_manual_sold_confirmation_commits_and_hides_reconciled_listing(
    qapp: object, ledger_db: object
) -> None:
    sku_id, listing_id = create_exception_listing(ledger_db, "RECON")
    vm = MissionControlViewModel(ledger_db)
    window = MissionControlWindow(ledger_db, view_model=vm)
    try:
        window._bind_snapshot(vm.read_snapshot())
        visible_title = window.exceptions.list_widget.item(0).text()
        assert "PID remote-RECON · HUD item RECON" in visible_title
        assert sku_id not in visible_title
        _select_entry(window, f"listing:{listing_id}")
        window.exceptions.mark_sold_button.click()
        sold = SkuRepository(ledger_db).get_sku(sku_id)
        assert sold is not None
        assert sold.state == SkuState.SOLD
        assert sold.final_sold_price == 30_000
        assert all(item.sku_id != sku_id for item in vm.read_snapshot().exceptions)
    finally:
        window.close()


def test_exception_queue_can_release_verified_unlisted_publish_hold(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    sku_id, listing_id = create_exception_listing(ledger_db, "UNLISTED-RECON")
    vm = MissionControlViewModel(ledger_db)
    window = MissionControlWindow(ledger_db, view_model=vm)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    try:
        window._bind_snapshot(vm.read_snapshot())
        _select_entry(window, f"listing:{listing_id}")
        assert not window.exceptions.release_unlisted_button.isHidden()
        window.exceptions.release_unlisted_button.click()

        repository = SkuRepository(ledger_db)
        released = repository.get_sku(sku_id)
        assert released is not None
        assert released.state == SkuState.ANALYZED
        assert ListingRepository(ledger_db).list_for_sku(sku_id) == []
        assert LedgerUnitOfWork(ledger_db).delete_or_liquidate_sku(
            sku_id, actor="test", reason="verified_unlisted"
        ) == "deleted"
        assert repository.get_sku(sku_id) is None
    finally:
        window.close()


def test_exception_queue_bulk_release_clears_legacy_publish_holds(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    sku_id, listing_id = create_exception_listing(ledger_db, "BULK-RECON")
    outbox = OutboxRepository(ledger_db)
    job, _created = outbox.enqueue(
        idempotency_key="legacy-bulk-publish-reconcile",
        job_type=OutboxJobType.PUBLISH,
        sku_id=sku_id,
        channel_code=ChannelCode.BUNJANG,
        listing_id=listing_id,
        payload={"price_krw": 30_000},
    )
    with ledger_db.write_transaction() as conn:
        conn.execute(
            "UPDATE outbox_jobs SET status = 'RECONCILE_REQUIRED' WHERE job_id = ?;",
            (job.job_id,),
        )
    vm = MissionControlViewModel(ledger_db)
    window = MissionControlWindow(ledger_db, view_model=vm)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    try:
        window._bind_snapshot(vm.read_snapshot())
        assert window.exceptions.release_all_button.isEnabled()
        window.exceptions.release_all_button.click()
        assert outbox.get_job(job.job_id) is None
        assert ListingRepository(ledger_db).get_listing(listing_id) is None
        sku = SkuRepository(ledger_db).get_sku(sku_id)
        assert sku is not None and sku.state == SkuState.ANALYZED
    finally:
        window.close()


def test_exception_queue_bulk_release_restores_three_reconciled_listings(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    entries = [
        create_exception_listing(ledger_db, f"BULK-LISTING-{index}") for index in range(1, 4)
    ]
    vm = MissionControlViewModel(ledger_db)
    window = MissionControlWindow(ledger_db, view_model=vm)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    try:
        window._bind_snapshot(vm.read_snapshot())
        listing_widget = window.exceptions.list_widget
        assert listing_widget.selectionMode() == QAbstractItemView.SelectionMode.ExtendedSelection
        assert window.exceptions.release_all_button.isEnabled()
        listing_widget.setFocus()
        QTest.keyClick(listing_widget, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        assert len(listing_widget.selectedItems()) == 3

        window.exceptions.release_all_button.click()

        listings = ListingRepository(ledger_db)
        skus = SkuRepository(ledger_db)
        for sku_id, listing_id in entries:
            assert listings.get_listing(listing_id) is None
            sku = skus.get_sku(sku_id)
            assert sku is not None and sku.state == SkuState.ANALYZED
    finally:
        window.close()
