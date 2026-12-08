from __future__ import annotations

import hashlib
import time
from datetime import datetime
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QPixmap
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QGridLayout,
    QLabel,
    QListWidget,
    QMessageBox,
    QPushButton,
)

import nnos.hud.views.studio_workspace as studio_workspace_module
from nnos.bootstrap import NnosRuntime, StudioFolderImportResult
from nnos.config.paths import StorageConfig
from nnos.domain.entities import KST, LiquidateTransitionCommand
from nnos.domain.enums import (
    BudgetBucket,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    OutboxJobType,
    ShotType,
    SkuState,
)
from nnos.gpu._studio_types import (
    StudioAssetBundle,
    StudioPipelineSpec,
    StudioRenderResult,
    VtonRenderOutcome,
)
from nnos.gpu.vram_orchestrator import GpuError, GPUTier
from nnos.hud.views.intake_review import IntakeReviewView
from nnos.hud.views.settings_view import SettingsView
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.hud.widgets.image_canvas import AspectImageCanvas, load_image_pixmap
from nnos.intelligence.bunjang_market_pricing import BunjangPriceEstimate
from nnos.intelligence.grouping import group_images_by_capture_time
from nnos.ledger.ai_pricing_cache_repo import AiPricingCacheRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


class _NoRetailPriceProvider:
    def get_retail_price(
        self, *, brand: str, product: str, category: str = ""
    ) -> None:
        del brand, product, category
        return None


def test_intake_tryon_option_is_disabled_and_hidden_by_default(qapp: object) -> None:
    view = IntakeReviewView()
    assert not view.enable_vton.isChecked()
    assert view.enable_vton.isHidden()
    view.close()
    _ = qapp


def test_studio_workspace_hides_dormant_vton_controls_by_default(
    qapp: object, ledger_db: object
) -> None:
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    assert workspace.vton_button.isHidden()
    assert workspace.compare_button.text() == "원본 ↔ 스튜디오"

    visible = StudioWorkspace(ledger_db, show_vton_controls=True)  # type: ignore[arg-type]
    assert not visible.vton_button.isHidden()
    visible.close()
    workspace.close()
    _ = qapp


def test_openrouter_lookbook_cancel_never_calls_generation_command(
    qapp: object, ledger_db: object
) -> None:
    calls: list[tuple[str, str]] = []
    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        lookbook_command=lambda sku_id, model: calls.append((sku_id, model)),
    )
    workspace._current_sku = SimpleNamespace(sku_id="sku-cancel", base_list_price_krw=50_000)
    workspace._confirm_openrouter_lookbook = lambda _price: None  # type: ignore[method-assign]
    workspace._request_openrouter_lookbook()
    assert calls == []
    workspace.close()
    _ = qapp


def test_studio_review_price_rows_and_action_buttons_use_compact_grid(
    qapp: object, ledger_db: object
) -> None:
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    workspace.resize(1920, 1080)
    workspace.show()
    qapp.processEvents()  # type: ignore[attr-defined]

    price_parent = workspace.price_input.parentWidget()
    assert price_parent is not None
    adjustments = [
        workspace.findChild(QPushButton, f"priceAdjust{name}")
        for name in ("minus5천", "minus1천", "plus1천", "plus5천")
    ]
    assert all(button is not None for button in adjustments)
    typed_adjustments = [button for button in adjustments if button is not None]
    assert len({button.y() for button in typed_adjustments}) == 1
    assert all(button.y() > workspace.price_input.y() for button in typed_adjustments)
    assert all(button.geometry().right() < price_parent.width() for button in typed_adjustments)
    assert workspace.ai_price_button.text() == "AI 추천가 적용"

    grid = workspace.findChild(QGridLayout, "studioActionGrid")
    assert grid is not None
    reconcile_widget = workspace.reconcile_channel_input.parentWidget()
    assert reconcile_widget is not None
    assert workspace.release_reconcile_button.parentWidget() is reconcile_widget
    expected_positions = {
        workspace.save_button: (0, 0, 1, 1),
        reconcile_widget: (0, 1, 1, 1),
        workspace.bunjang_selected_button: (1, 0, 1, 1),
        workspace.bunjang_all_button: (1, 1, 1, 1),
    }
    assert grid.count() == 4
    for button, expected in expected_positions.items():
        index = grid.indexOf(button)
        assert index >= 0
        assert grid.getItemPosition(index) == expected
    workspace.close()


def test_studio_hides_duplicate_and_legacy_bunjang_actions(
    qapp: object, ledger_db: object, tmp_path: Path
) -> None:
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    labels = {button.text() for button in workspace.findChildren(QPushButton)}
    assert {
        "📁 촬영 폴더 불러오기",
        "✨ 선택 AI 분석",
        "✨ 전체 AI 분석",
        "🎨 스튜디오 누끼",
        "🎨 전체 스튜디오 누끼",
    } <= labels
    assert not labels.intersection(
        {
            "📥 번개 원장 1:1 불러오기",
            "🔄 번개 리스트 동기화",
            "📦 번개 50벌씩 내보내기",
            "🧪 번개 준비 테스트",
            "🍎 후루츠 선택 등록",
            "🍎 후루츠 전체 등록",
            "🏷 밴드 선택 예약 추가",
            "🚀 미반영 전체 번개 반영",
        }
    )
    settings = SettingsView(
        StorageConfig.load(app_root=tmp_path),
        SimpleNamespace(get=lambda _key: ""),  # type: ignore[arg-type]
    )
    assert settings.bunjang_recovery_button.text() == "📥 번개 원장 1:1 불러오기"
    settings.close()
    workspace.close()
    _ = qapp


def test_settings_hides_dormant_vton_sections_until_requested(
    qapp: object, tmp_path: Path
) -> None:
    storage = StorageConfig.load(app_root=tmp_path)
    store = SimpleNamespace(get=lambda _key: "")

    settings = SettingsView(storage, store)  # type: ignore[arg-type]
    assert settings.fal_api_key_input.isHidden()
    assert settings.open_vton_templates_button.isHidden()
    assert settings.vton_templates_path.isHidden()

    enabled = SettingsView(
        storage,
        store,  # type: ignore[arg-type]
        show_vton_controls=True,
    )
    assert not enabled.fal_api_key_input.isHidden()
    assert not enabled.open_vton_templates_button.isHidden()
    assert not enabled.vton_templates_path.isHidden()
    enabled.close()
    settings.close()
    _ = qapp


def test_studio_lists_transferred_inventory_and_saves_edits(
    qapp: object, ledger_db: object
) -> None:
    uow = LedgerUnitOfWork(ledger_db)  # type: ignore[arg-type]
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    first_sku_id = ""
    for index in range(43):
        sku = uow.register_sku(
            sku_code=f"NN-TRANSFER-{index:03d}",
            content_uid=f"transfer-content-{index:03d}",
            title=f"Transferred garment {index:03d}",
            base_list_price_krw=20_000,
            gender_target=GenderTarget.UNISEX,
        )
        if index == 0:
            first_sku_id = sku.sku_id

    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        save_command=lambda sku_id, version, fields: repository.update_sku(
            sku_id, expected_lock_version=version, **fields
        ),
    )
    workspace.resize(1100, 700)
    workspace.show()
    QTest.qWait(20)
    assert workspace.inventory_list.count() == 43
    assert (
        workspace.inventory_list.horizontalScrollBarPolicy()
        == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    )
    first_card = next(iter(workspace.inventory_cards.values()))
    assert first_card.geometry().right() <= workspace.inventory_list.viewport().width()
    assert first_card.state_label.geometry().right() <= first_card.width()
    first_item = workspace.inventory_list.item(0)
    assert first_item.text().startswith("Transferred garment 000\n20,000원 · 사진 0장")
    assert "NN-TRANSFER-000" not in first_item.text()
    target_row = next(
        row
        for row in range(workspace.inventory_list.count())
        if workspace.inventory_list.item(row).data(256) == first_sku_id
    )
    workspace.inventory_list.setCurrentRow(target_row)
    workspace.price_input.setValue(37_000)
    workspace.brand_input.setText("Studio Brand")
    workspace.save_current()

    saved = repository.get_sku(first_sku_id)
    assert saved is not None
    assert saved.base_list_price_krw == 37_000
    assert saved.band_list_price_krw == 37_000
    assert saved.brand == "Studio Brand"
    workspace.close()
    _ = qapp


def test_studio_inventory_is_ordered_by_first_capture_time(
    qapp: object, ledger_db: object, tmp_path: Path
) -> None:
    later = _write_photo(tmp_path / "capture_20261201_120500_later.jpg")
    earlier = _write_photo(tmp_path / "capture_20261201_115900_earlier.jpg")
    _create_photographed_sku(ledger_db, "A-LATER", (later,))
    earlier_id = _create_photographed_sku(ledger_db, "Z-EARLIER", (earlier,))

    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]

    assert workspace.inventory_list.item(0).data(256) == earlier_id
    workspace.close()
    _ = qapp


def test_aspect_canvas_retains_original_size_when_resized(qapp: object) -> None:
    canvas = AspectImageCanvas()
    original = QPixmap(320, 240)
    original.fill()
    canvas.set_pixmap(original)
    original_size = canvas.source_pixmap.size()

    for width, height in ((640, 480), (1280, 720), (240, 900), (320, 240)) * 3:
        canvas.resize(width, height)
        assert canvas.source_pixmap.size() == original_size
        assert canvas.source_pixmap.size() == original.size()
    canvas.close()
    _ = qapp


def _create_photographed_sku(
    db: object,
    suffix: str,
    photo_paths: tuple[Path, ...] = (),
) -> str:
    uow = LedgerUnitOfWork(db)  # type: ignore[arg-type]
    repository = SkuRepository(db)  # type: ignore[arg-type]
    sku = uow.register_sku(
        sku_code=f"NN-STUDIO-{suffix}",
        content_uid=f"studio-content-{suffix}",
        title=f"Studio item {suffix}",
        brand="Test Brand",
        size="M",
        base_list_price_krw=25_000,
    )
    for index, path in enumerate(photo_paths):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        repository.add_media(
            sku_id=sku.sku_id,
            original_path=str(path),
            original_sha256=digest,
            shot_type=ShotType.FRONT if index == 0 else ShotType.DETAIL,
            sort_order=index,
            is_primary=index == 0,
        )
    uow.transition_sku_state(
        sku.sku_id,
        SkuState.PHOTOGRAPHED,
        event_type="SKU_PHOTOGRAPHED",
        actor="studio_test",
    )
    return sku.sku_id


def _write_photo(
    path: Path,
    *,
    orientation: int | None = None,
    captured_at: str | None = None,
) -> Path:
    color = tuple(hashlib.sha256(path.name.encode()).digest()[:3])
    image = Image.new("RGB", (80, 40), color)
    exif = Image.Exif()
    if orientation is not None:
        exif[274] = orientation
    if captured_at is not None:
        exif[36867] = captured_at
    image.save(path, format="JPEG", exif=exif)
    return path


def _create_ready_bunjang_sku(
    db: object, tmp_path: Path, suffix: str
) -> str:
    uow = LedgerUnitOfWork(db)  # type: ignore[arg-type]
    repository = SkuRepository(db)  # type: ignore[arg-type]
    sku = uow.register_sku(
        sku_code=f"NN-READY-{suffix}",
        content_uid=f"ready-content-{suffix}",
        title=f"Ready item {suffix}",
        brand="Test Brand",
        size="M",
        category="코트",
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=31_000,
    )
    uow.transition_sku_state(
        sku.sku_id,
        SkuState.PHOTOGRAPHED,
        event_type="TEST_PHOTOGRAPHED",
        actor="studio_test",
    )
    uow.transition_sku_state(
        sku.sku_id,
        SkuState.ANALYZED,
        event_type="TEST_ANALYZED",
        actor="studio_test",
    )
    photo = _write_photo(tmp_path / f"ready-{suffix}.jpg")
    repository.add_media(
        sku_id=sku.sku_id,
        original_path=str(photo),
        original_sha256=hashlib.sha256(photo.read_bytes()).hexdigest(),
        shot_type=ShotType.FRONT,
        is_primary=True,
    )
    return sku.sku_id


def _select_inventory_rows(workspace: StudioWorkspace, rows: tuple[int, ...]) -> None:
    workspace.inventory_list.clearSelection()
    workspace.inventory_list.setCurrentRow(rows[0])
    for row in rows:
        workspace.inventory_list.item(row).setSelected(True)


def _create_linked_bunjang_sku(
    db: object,
    suffix: str,
    *,
    dirty: bool = False,
    hidden: bool = False,
) -> str:
    sku_id = _create_photographed_sku(db, f"BUNJANG-{suffix}")
    repository = SkuRepository(db)  # type: ignore[arg-type]
    sku = repository.get_sku(sku_id)
    assert sku is not None
    attributes = dict(sku.attributes)
    attributes["bunjang_sync_dirty"] = dirty
    attributes["bunjang_hidden"] = hidden
    repository.update_sku(
        sku_id, expected_lock_version=sku.lock_version, attributes=attributes
    )
    ListingRepository(db).create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BUNJANG,
        listed_price_krw=25_000,
        listing_status=ListingStatus.DELISTED if hidden else ListingStatus.ACTIVE,
        remote_listing_id=f"remote-{suffix}",
    )
    return sku_id


def _workspace_row_for_sku(workspace: StudioWorkspace, sku_id: str) -> int:
    return next(
        row
        for row in range(workspace.inventory_list.count())
        if workspace.inventory_list.item(row).data(256) == sku_id
    )


def _wait_for_background_task(workspace: StudioWorkspace) -> None:
    for _ in range(500):
        QTest.qWait(10)
        if workspace._active_task is None:
            return
    raise AssertionError("Studio workspace background task did not finish")


def test_delete_hard_deletes_unlisted_draft_and_keeps_source_media(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    sku_id = _create_photographed_sku(ledger_db, "DELETE")
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    messages: list[str] = []
    workspace.status_message.connect(messages.append)
    monkeypatch.setattr(  # type: ignore[attr-defined]
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )

    workspace.inventory_list.setFocus()
    QTest.keyClick(workspace.inventory_list, Qt.Key.Key_Delete)

    assert workspace.inventory_list.count() == 0
    assert SkuRepository(ledger_db).get_sku(sku_id) is None  # type: ignore[arg-type]
    assert LedgerUnitOfWork(ledger_db).list_events(sku_id) == []  # type: ignore[arg-type]
    assert messages[-1] == "완전 삭제 1건 · 폐기 0건"
    disposed_index = workspace.state_filter.findData(SkuState.LIQUIDATED.value)
    workspace.state_filter.setCurrentIndex(disposed_index)
    assert workspace.inventory_list.count() == 0
    workspace.close()
    _ = qapp


def test_registered_sku_is_not_exposed_in_studio_workspace(
    qapp: object, ledger_db: object, tmp_path: Path, monkeypatch: object
) -> None:
    photo = _write_photo(tmp_path / "listed-delete.jpg")
    sku_id = _create_photographed_sku(ledger_db, "LISTED-DELETE", (photo,))
    uow = LedgerUnitOfWork(ledger_db)  # type: ignore[arg-type]
    uow.transition_sku_state(
        sku_id,
        SkuState.ANALYZED,
        event_type="SKU_ANALYZED",
        actor="studio_test",
    )
    uow.transition_sku_state(
        sku_id,
        SkuState.LISTED,
        event_type="SKU_LISTED",
        actor="studio_test",
    )
    ListingRepository(ledger_db).create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BUNJANG,
        listed_price_krw=25_000,
        listing_status=ListingStatus.ACTIVE,
    )
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    assert workspace.state_filter.currentData() == "UNLISTED"
    assert all(
        workspace.inventory_list.item(row).data(256) != sku_id
        for row in range(workspace.inventory_list.count())
    )
    assert workspace.state_filter.findData("LISTED_ACTIVE") == -1
    workspace.close()
    _ = qapp


def test_studio_status_filters_separate_unlisted_and_registered_inventory(
    qapp: object, ledger_db: object
) -> None:
    uow = LedgerUnitOfWork(ledger_db)  # type: ignore[arg-type]
    sourced_id = uow.register_sku(
        sku_code="NN-FILTER-SOURCED", content_uid="filter-sourced"
    ).sku_id
    ListingRepository(ledger_db).create_listing(
        sku_id=sourced_id,
        channel_code=ChannelCode.BUNJANG,
        listed_price_krw=20_000,
        listing_status=ListingStatus.DRAFT,
    )
    photographed_id = _create_photographed_sku(ledger_db, "FILTER-PHOTO")
    analyzed_id = _create_photographed_sku(ledger_db, "FILTER-ANALYZED")
    uow.transition_sku_state(
        analyzed_id,
        SkuState.ANALYZED,
        event_type="SKU_ANALYZED",
        actor="studio_test",
    )
    listed_id = _create_photographed_sku(ledger_db, "FILTER-LISTED")
    rotating_id = _create_photographed_sku(ledger_db, "FILTER-ROTATING")
    disposed_id = _create_photographed_sku(ledger_db, "FILTER-DISPOSED")
    for sku_id in (listed_id, rotating_id, disposed_id):
        uow.transition_sku_state(
            sku_id,
            SkuState.ANALYZED,
            event_type="SKU_ANALYZED",
            actor="studio_test",
        )
        uow.transition_sku_state(
            sku_id,
            SkuState.LISTED,
            event_type="SKU_LISTED",
            actor="studio_test",
        )
    uow.transition_sku_state(
        rotating_id,
        SkuState.ROTATING,
        event_type="SKU_ROTATING",
        actor="studio_test",
    )
    uow.liquidate_sku_and_delist_all(
        LiquidateTransitionCommand(
            sku_id=disposed_id, actor="studio_test", reason="filter-test"
        )
    )

    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    assert workspace.state_filter.count() == 3
    assert workspace.state_filter.currentData() == "UNLISTED"
    assert {
        workspace.inventory_list.item(row).data(256)
        for row in range(workspace.inventory_list.count())
    } == {photographed_id, analyzed_id}
    workspace.state_filter.setCurrentIndex(
        workspace.state_filter.findData(SkuState.LIQUIDATED.value)
    )
    terminal_ids = {
        workspace.inventory_list.item(row).data(256)
        for row in range(workspace.inventory_list.count())
    }
    assert terminal_ids == {disposed_id}
    workspace.state_filter.setCurrentIndex(workspace.state_filter.findData("UNLISTED"))
    listed_ids = {
        workspace.inventory_list.item(row).data(256)
        for row in range(workspace.inventory_list.count())
    }
    assert listed_ids == {photographed_id, analyzed_id}
    assert listed_id not in listed_ids and rotating_id not in listed_ids
    workspace.state_filter.setCurrentIndex(
        workspace.state_filter.findData(SkuState.LIQUIDATED.value)
    )
    assert [
        workspace.inventory_list.item(row).data(256)
        for row in range(workspace.inventory_list.count())
    ] == [disposed_id]
    workspace.close()
    _ = qapp


def test_studio_sync_active_filter_lists_linked_products_and_clears_empty_review(
    qapp: object, ledger_db: object
) -> None:
    sku_id = _create_linked_bunjang_sku(ledger_db, "SYNCED-ACTIVE")
    dirty_id = _create_linked_bunjang_sku(ledger_db, "SYNCED-DIRTY", dirty=True)
    hidden_id = _create_linked_bunjang_sku(ledger_db, "SYNCED-HIDDEN", hidden=True)
    sold_id = _create_linked_bunjang_sku(ledger_db, "SYNCED-SOLD")
    liquidated_id = _create_linked_bunjang_sku(ledger_db, "SYNCED-LIQUIDATED")
    with ledger_db.write_transaction() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "UPDATE channel_listings SET listing_status = 'SOLD_HERE' "
            "WHERE sku_id = ?;",
            (sold_id,),
        )
    LedgerUnitOfWork(ledger_db).liquidate_sku_and_delist_all(
        LiquidateTransitionCommand(
            sku_id=liquidated_id,
            actor="studio_test",
            reason="active-filter-exclusion-test",
        )
    )
    repository = SkuRepository(ledger_db)
    sku = repository.get_sku(sku_id)
    assert sku is not None
    repository.update_sku(
        sku_id,
        expected_lock_version=sku.lock_version,
        title="메종 키츠네 가디건",
        brand="메종 키츠네",
    )
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    assert workspace.state_filter.currentData() == "UNLISTED"
    assert workspace.state_filter.itemText(1) == "동기화 · 활성 상품 (전체)"

    workspace.state_filter.setCurrentIndex(workspace.state_filter.findData("SYNCED_ACTIVE"))
    visible_ids = {
        workspace.inventory_list.item(row).data(256)
        for row in range(workspace.inventory_list.count())
    }
    assert visible_ids == {sku_id, dirty_id, hidden_id}
    workspace.inventory_list.setCurrentRow(_workspace_row_for_sku(workspace, sku_id))
    assert workspace._current_sku is not None
    assert workspace.title_input.text() == "메종 키츠네 가디건"
    assert "remote-SYNCED-ACTIVE" in workspace.bunjang_sync_label.text()

    workspace.state_filter.setCurrentIndex(workspace.state_filter.findData("UNLISTED"))
    assert workspace.inventory_list.count() == 0
    assert workspace._current_sku is None
    assert workspace.title_input.text() == ""
    assert workspace.brand_input.text() == ""
    assert workspace.price_input.value() == 0
    assert workspace.bunjang_sync_label.isHidden()
    assert workspace.tags_label.text() == "태그 없음"
    assert not workspace.save_button.isEnabled()
    workspace.close()
    _ = qapp


def test_merge_moves_media_and_liquidates_source_sku(
    qapp: object, ledger_db: object, tmp_path: Path
) -> None:
    target_path = _write_photo(tmp_path / "target.jpg")
    source_path = _write_photo(tmp_path / "source.jpg")
    target_id = _create_photographed_sku(
        ledger_db, "MERGE-A", (target_path,)
    )
    source_id = _create_photographed_sku(
        ledger_db, "MERGE-B", (source_path,)
    )
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    target_row = next(
        row
        for row in range(workspace.inventory_list.count())
        if workspace.inventory_list.item(row).data(256) == target_id
    )
    source_row = next(
        row
        for row in range(workspace.inventory_list.count())
        if workspace.inventory_list.item(row).data(256) == source_id
    )
    _select_inventory_rows(workspace, (target_row, source_row))

    workspace.merge_selected_skus()

    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    assert len(repository.list_media(target_id)) == 2
    assert repository.list_media(source_id) == []
    assert repository.get_sku(source_id).state == SkuState.LIQUIDATED  # type: ignore[union-attr]
    assert all(
        item.data(256) != source_id
        for row in range(workspace.inventory_list.count())
        for item in (workspace.inventory_list.item(row),)
    )
    with ledger_db.read_connection() as connection:  # type: ignore[attr-defined]
        assert connection.execute(
            "SELECT COUNT(*) FROM grouping_boundary_history WHERE is_cut = 0;"
        ).fetchone()[0] == 1
    workspace.close()
    _ = qapp


def test_split_selected_photos_creates_photographed_sku(
    qapp: object, ledger_db: object, tmp_path: Path
) -> None:
    paths = tuple(_write_photo(tmp_path / f"split-{index}.jpg") for index in range(3))
    source_id = _create_photographed_sku(ledger_db, "SPLIT", paths)
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    filmstrip = workspace.filmstrip
    filmstrip.clearSelection()
    filmstrip.item(1).setSelected(True)
    filmstrip.item(2).setSelected(True)

    workspace.split_selected_media()

    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    remaining = repository.list_media(source_id)
    created_skus = [
        sku
        for sku in workspace._skus
        if sku.sku_id != source_id
    ]
    assert len(remaining) == 1
    assert len(created_skus) == 1
    assert created_skus[0].state == SkuState.PHOTOGRAPHED
    assert len(repository.list_media(created_skus[0].sku_id)) == 2
    assert any(
        event.event_type == "SKU_MEDIA_SPLIT"
        for event in LedgerUnitOfWork(ledger_db).list_events(source_id)  # type: ignore[arg-type]
    )
    with ledger_db.read_connection() as connection:  # type: ignore[attr-defined]
        assert connection.execute(
            "SELECT COUNT(*) FROM grouping_boundary_history WHERE is_cut = 1;"
        ).fetchone()[0] == 1
    workspace.close()
    _ = qapp


def test_exif_orientation_is_applied_when_loading_image(
    qapp: object, tmp_path: Path
) -> None:
    oriented_path = _write_photo(tmp_path / "portrait.jpg", orientation=6)

    pixmap = load_image_pixmap(oriented_path)

    assert not pixmap.isNull()
    assert pixmap.width() == 40
    assert pixmap.height() == 80
    canvas = AspectImageCanvas()
    canvas.load_path(oriented_path)
    assert canvas.source_pixmap.size() == pixmap.size()
    canvas.close()
    _ = qapp


def test_import_studio_folder_splits_groups_at_capture_time_gap(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    captures = (
        "capture_20260101_120000_a.jpg",
        "capture_20260101_120100_b.jpg",
        "capture_20260101_120400_c.jpg",
        "capture_20260101_120500_d.jpg",
    )
    for filename in captures:
        _write_photo(tmp_path / filename)
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "media")

    result = runtime.import_studio_folder(tmp_path)

    assert len(result.created_sku_ids) == 2
    assert [
        len(SkuRepository(ledger_db).list_media(sku_id))
        for sku_id in result.created_sku_ids
    ] == [2, 2]


def test_import_preserves_each_numeric_product_subfolder(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    product_sizes = {"item_a": 5, "item_b": 6, "item_c": 4}
    for product_index, (folder_name, photo_count) in enumerate(product_sizes.items()):
        folder = tmp_path / folder_name
        folder.mkdir()
        for index in range(1, photo_count + 1):
            _write_photo(
                folder / f"{index:02d}.jpg",
                captured_at=f"2026:12:0{product_index + 1} {index:02d}:00:00",
            )

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "media")

    result = runtime.import_studio_folder(tmp_path)

    assert len(result.created_sku_ids) == 3
    repository = SkuRepository(ledger_db)
    imported = {
        repository.get_sku(sku_id).title: repository.list_media(sku_id)
        for sku_id in result.created_sku_ids
    }
    assert {title: len(media) for title, media in imported.items()} == product_sizes
    assert all(
        Path(item.original_path).parent.name == "media_vault"
        and Path(item.original_path).is_file()
        for media in imported.values()
        for item in media
    )


def test_import_keeps_numeric_root_sequence_as_one_ordered_product(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    for index in (1, 2, 3):
        _write_photo(
            tmp_path / f"{index:02d}.jpg",
            captured_at=f"2026:12:01 {index + 8:02d}:00:00",
        )
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "media")

    result = runtime.import_studio_folder(tmp_path)

    assert len(result.created_sku_ids) == 1
    media = SkuRepository(ledger_db).list_media(result.created_sku_ids[0])
    assert len(media) == 3
    assert all(Path(item.original_path).parent.name == "media_vault" for item in media)
    assert [item.captured_at for item in media] == sorted(
        item.captured_at for item in media
    )


def test_import_metadata_marks_root_images_as_one_product(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    (tmp_path / "metadata.json").write_text("{}", encoding="utf-8")
    for index, capture_hour in enumerate((10, 12, 14, 16)):
        _write_photo(
            tmp_path / f"IMG_{index:04d}.jpg",
            captured_at=f"2026:12:01 {capture_hour:02d}:00:00",
        )
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "media")

    result = runtime.import_studio_folder(tmp_path)

    assert len(result.created_sku_ids) == 1
    assert len(SkuRepository(ledger_db).list_media(result.created_sku_ids[0])) == 4


def test_folder_import_feedback_selects_first_item_and_restores_liquidated_duplicate(
    qapp: object,
    ledger_db: LedgerDatabase,
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    folder = tmp_path / "shoot"
    folder.mkdir()
    _write_photo(folder / "single-garment.jpg")
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "media")

    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        folder_import=runtime.import_studio_folder,
    )
    messages: list[str] = []
    workspace.status_message.connect(messages.append)
    monkeypatch.setattr(  # type: ignore[attr-defined]
        QFileDialog, "getExistingDirectory", lambda *_args: str(folder)
    )

    workspace._choose_folder()
    _wait_for_background_task(workspace)

    created_sku = next(sku for sku in workspace._skus if sku.state == SkuState.PHOTOGRAPHED)
    assert workspace.inventory_list.currentItem().data(256) == created_sku.sku_id
    assert messages[-1] == "불러오기 완료 · 신규 1벌, 기존 중복 0벌 스킵"

    runtime.unit_of_work.liquidate_sku_and_delist_all(
        LiquidateTransitionCommand(
            sku_id=created_sku.sku_id,
            actor="studio_test",
            reason="restore-test",
        )
    )
    workspace.refresh()
    guidance: list[str] = []
    monkeypatch.setattr(  # type: ignore[attr-defined]
        QMessageBox,
        "information",
        lambda _parent, _title, text: guidance.append(text),
    )
    workspace._choose_folder()
    _wait_for_background_task(workspace)

    assert messages[-1] == "불러오기 완료 · 신규 0벌, 기존 중복 1벌(폐기 포함) 스킵"
    assert guidance == [
        (
            "이미 폐기된 상품 1벌이 있습니다. 상단 필터를 '폐기'로 바꾸어 "
            "복구하거나 새 폴더를 선택하세요."
        )
    ]
    disposed_index = workspace.state_filter.findData(SkuState.LIQUIDATED.value)
    workspace.state_filter.setCurrentIndex(disposed_index)
    workspace.inventory_list.setCurrentRow(0)
    assert workspace.restore_button.isEnabled()

    workspace.restore_selected_skus()

    restored = SkuRepository(ledger_db).get_sku(created_sku.sku_id)
    assert restored is not None and restored.state == SkuState.PHOTOGRAPHED
    unlisted_index = workspace.state_filter.findData("UNLISTED")
    workspace.state_filter.setCurrentIndex(unlisted_index)
    assert workspace.inventory_list.count() == 1
    assert any(
        event.event_type == "SKU_RESTORED_FROM_LIQUIDATED"
        for event in LedgerUnitOfWork(ledger_db).list_events(created_sku.sku_id)
    )
    workspace.close()
    _ = qapp


def test_deleted_folder_import_can_be_reloaded_with_same_uid(
    qapp: object,
    ledger_db: LedgerDatabase,
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    folder = tmp_path / "rework-shoot"
    folder.mkdir()
    source_photo = _write_photo(folder / "same-garment.jpg")
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "media")
    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        folder_import=runtime.import_studio_folder,
    )
    monkeypatch.setattr(  # type: ignore[attr-defined]
        QFileDialog, "getExistingDirectory", lambda *_args: str(folder)
    )
    monkeypatch.setattr(  # type: ignore[attr-defined]
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )

    workspace._choose_folder()
    _wait_for_background_task(workspace)
    first_id = workspace._skus[0].sku_id
    first_uid = workspace._skus[0].content_uid
    retained_copy = Path(SkuRepository(ledger_db).list_media(first_id)[0].original_path)
    assert retained_copy.is_file()
    assert source_photo.is_file()
    workspace.inventory_list.setCurrentRow(0)
    workspace.delete_selected_skus()

    assert SkuRepository(ledger_db).get_sku(first_id) is None
    assert not retained_copy.exists()
    assert source_photo.is_file()
    reimported = runtime.import_studio_folder(folder)
    assert len(reimported.created_sku_ids) == 1
    second_id = reimported.created_sku_ids[0]
    assert second_id != first_id
    second = SkuRepository(ledger_db).get_sku(second_id)
    assert second is not None and second.content_uid == first_uid
    workspace.close()
    _ = qapp


def test_folder_import_feedback_includes_per_group_error_reason(
    qapp: object, ledger_db: LedgerDatabase, tmp_path: Path, monkeypatch: object
) -> None:
    error = "bad.jpg: PermissionError: 파일을 읽을 수 없습니다."
    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        folder_import=lambda _folder: StudioFolderImportResult(
            created_sku_ids=(),
            duplicate_count=0,
            liquidated_duplicate_count=0,
            errors=(error,),
        ),
    )
    messages: list[str] = []
    workspace.status_message.connect(messages.append)
    monkeypatch.setattr(  # type: ignore[attr-defined]
        QFileDialog, "getExistingDirectory", lambda *_args: str(tmp_path)
    )

    workspace._choose_folder()
    _wait_for_background_task(workspace)

    assert messages[-1] == f"불러오기 완료 · 신규 0벌, 기존 중복 0벌 스킵 · 오류 1건: {error}"
    workspace.close()
    _ = qapp


def test_grouping_uses_exif_capture_time_gap(tmp_path: Path) -> None:
    times = ("12:00:00", "12:01:00", "12:05:00", "12:06:00")
    paths = tuple(
        _write_photo(
            tmp_path / f"photo-{index}.jpg",
            captured_at=f"2026:01:01 {capture_time}",
        )
        for index, capture_time in enumerate(times)
    )

    groups = group_images_by_capture_time(paths)

    assert [len(group) for group in groups] == [2, 2]


def test_gpu_dependency_error_falls_back_to_openrouter_for_studio_analysis(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    photo = _write_photo(tmp_path / "studio-fallback.jpg")
    sku_id = _create_photographed_sku(ledger_db, "GPU-FALLBACK", (photo,))

    class GpuWithoutOptionalDeps:
        def perceive_product(self, _paths: object) -> object:
            raise GpuError(
                "SigLIP requires optional dependencies 'torch' and 'transformers'"
            )

    class OpenRouter:
        calls: list[dict[str, object]] = []

        def call_role(self, role: str, prompt: str, **kwargs: object) -> SimpleNamespace:
            self.calls.append({"role": role, "prompt": prompt, **kwargs})
            return SimpleNamespace(
                data={
                    "seo_title": "테스트 코트 M",
                    "brand": "Fallback Brand",
                    "category": "코트",
                    "size": "M",
                    "gender_target": "WOMEN",
                    "condition": "사용감 적음",
                    "visual_condition_grade": "A",
                    "condition_signals": ["소매 미세 사용감"],
                    "garment_season": "ALL_SEASON",
                    "market_tier": "MAINSTREAM",
                    "color": "네이비",
                    "material": "울",
                    "measurements": {"chest_cm": 99, "length_cm": 88},
                    "measurement_source": "none",
                    "description": "상태 좋은 테스트 코트입니다.",
                    "ai_suggested_price": 42_000,
                },
                usage_id="usage-fallback",
            )

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.gpu_worker = GpuWithoutOptionalDeps()
    runtime.openrouter_client = OpenRouter()
    runtime.use_local_siglip = True
    runtime.retail_price_provider = _NoRetailPriceProvider()  # type: ignore[assignment]

    assert runtime.analyze_studio_skus((sku_id,)) == (sku_id,)

    updated = SkuRepository(ledger_db).get_sku(sku_id)
    assert updated is not None
    assert updated.state == SkuState.ANALYZED
    assert updated.brand == "Fallback Brand"
    assert updated.category == "코트"
    assert updated.size == "확인 필요"
    assert updated.measurements == {}
    assert "Measurements" not in updated.description
    assert updated.base_list_price_krw == 42_000
    assert runtime.openrouter_client.calls[0]["bucket"] == BudgetBucket.INTAKE


def test_same_studio_images_reuse_vision_analysis_cache(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    photo = _write_photo(tmp_path / "studio-cache.jpg")
    sku_id = _create_photographed_sku(ledger_db, "VISION-CACHE", (photo,))

    class OpenRouter:
        calls = 0

        def call_role(self, _role: str, _prompt: str, **_kwargs: object) -> SimpleNamespace:
            self.calls += 1
            return SimpleNamespace(
                data={
                    "brand": "DAKS",
                    "category": "코트",
                    "size": "M",
                    "gender_target": "UNISEX",
                    "condition": "사용감 적음",
                    "visual_condition_grade": "A",
                    "condition_signals": [],
                    "garment_season": "ALL_SEASON",
                    "market_tier": "MAINSTREAM",
                    "model_line": "",
                    "style_code": "",
                    "material": "",
                    "measurement_source": "none",
                    "item_comment": "무난한 실루엣의 코트입니다.",
                    "styling": "",
                    "ai_suggested_price": 42_000,
                },
                usage_id=f"usage-{self.calls}",
            )

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.use_local_siglip = False
    runtime.openrouter_client = OpenRouter()
    runtime.retail_price_provider = _NoRetailPriceProvider()  # type: ignore[assignment]

    pricing_cache = AiPricingCacheRepository(ledger_db)
    pricing_cache.save_comparable_judgment(
        "old-judge-cache", {"kept_indices": []}, sku_id=sku_id
    )
    pricing_cache.save_web_anchor(
        "old-web-anchor-cache", {"used_mid_krw": 123_000}, sku_id=sku_id
    )

    assert runtime.analyze_studio_skus((sku_id,)) == (sku_id,)
    assert runtime.analyze_studio_skus((sku_id,)) == (sku_id,)
    assert runtime.openrouter_client.calls == 1
    assert runtime.analyze_studio_skus((sku_id,), force_refresh=True) == (sku_id,)
    assert runtime.openrouter_client.calls == 2
    assert pricing_cache.get_comparable_judgment("old-judge-cache") is None
    assert pricing_cache.get_web_anchor("old-web-anchor-cache") is None
    with ledger_db.read_connection() as conn:
        refreshed_vision_rows = conn.execute(
            "SELECT COUNT(*) AS count FROM vision_analysis_cache WHERE sku_id = ?;",
            (sku_id,),
        ).fetchone()
    assert int(refreshed_vision_rows["count"]) == 1


def test_manual_brand_correction_learns_the_previous_brand_alias(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_photographed_sku(ledger_db, "BRAND-ALIAS-LEARNING")
    repository = SkuRepository(ledger_db)
    current = repository.get_sku(sku_id)
    assert current is not None
    repository.update_sku(
        sku_id,
        expected_lock_version=current.lock_version,
        brand="DAKS",
    )
    current = repository.get_sku(sku_id)
    assert current is not None

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    corrected = runtime.save_studio_sku(
        sku_id,
        current.lock_version,
        {"brand": "헤지스 / HAZZYS"},
    )

    assert corrected.brand == "헤지스 / HAZZYS"
    from nnos.ledger.vision_cache_repo import VisionCacheRepository

    assert VisionCacheRepository(ledger_db).match_learned_brand("DAKS") == (
        "헤지스 / HAZZYS"
    )


def test_wooyoungmi_price_drop_is_locked_for_studio_review(
    ledger_db: LedgerDatabase,
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    import nnos.services.analysis_service as analysis_service_module
    from nnos.intelligence.pricing_engine_v2 import calculate_price_v2 as calculate

    photo = _write_photo(tmp_path / "wooyoungmi-front.jpg")
    sku_id = _create_photographed_sku(ledger_db, "WOOYOUNGMI-PRICE-REVIEW", (photo,))
    repository = SkuRepository(ledger_db)
    sku = repository.get_sku(sku_id)
    assert sku is not None
    attributes = dict(sku.attributes)
    attributes["bunjang_remote_price_krw"] = 180_000
    sku = repository.update_sku(
        sku_id,
        expected_lock_version=sku.lock_version,
        brand="WOOYOUNGMI",
        base_list_price_krw=180_000,
        attributes=attributes,
    )

    class OpenRouter:
        def call_role(self, _role: str, _prompt: str, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(
                data={
                    "brand": "WOOYOUNGMI",
                    "category": "코트",
                    "size": "M",
                    "gender_target": "MEN",
                    "title": "우영미 울 코트",
                    "seo_title": "우영미 울 코트",
                    "condition": "양호",
                    "condition_notes": "양호",
                    "visual_condition_grade": "A",
                    "condition_signals": [],
                    "garment_season": "SUMMER",
                    "market_tier": "HIGH_END",
                    "color": "",
                    "material": "울",
                    "measurements": None,
                    "measurement_source": "none",
                    "item_comment": "상태 좋은 코트입니다.",
                    "styling": "단정하게 연출하기 좋습니다.",
                    "hashtags": [],
                    "search_keywords": ["우영미 코트"],
                    "ai_suggested_price": 64_000,
                },
                usage_id="usage-wooyoungmi-price-review",
            )

    class MarketProvider:
        def estimate(self, **_kwargs: object) -> BunjangPriceEstimate:
            return BunjangPriceEstimate()

    original_calculate = calculate

    def calculate_at_fixed_date(**kwargs: object) -> object:
        kwargs["now"] = datetime(2026, 12, 8, tzinfo=KST)
        return original_calculate(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(
        analysis_service_module,
        "calculate_price_v2",
        calculate_at_fixed_date,
    )
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.use_local_siglip = False
    runtime.retail_price_provider = _NoRetailPriceProvider()  # type: ignore[assignment]
    runtime.openrouter_client = OpenRouter()
    runtime.bunjang_price_client = MarketProvider()

    assert runtime.analyze_sku(sku_id) == (sku_id,)
    analyzed = repository.get_sku(sku_id)
    assert analyzed is not None
    assert analyzed.base_list_price_krw == 64_000
    assert analyzed.attributes["price_review_required"] is True
    assert "30% 이상 하락" in str(analyzed.attributes["price_review_reason"])


def test_studio_analysis_preserves_manually_locked_brand_and_gender(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    photos = (
        _write_photo(tmp_path / "locked-brand.jpg"),
        _write_photo(tmp_path / "locked-gender.jpg"),
    )
    brand_sku_id = _create_photographed_sku(ledger_db, "LOCKED-BRAND", (photos[0],))
    gender_sku_id = _create_photographed_sku(ledger_db, "LOCKED-GENDER", (photos[1],))
    repository = SkuRepository(ledger_db)
    brand_sku = repository.get_sku(brand_sku_id)
    gender_sku = repository.get_sku(gender_sku_id)
    assert brand_sku is not None and gender_sku is not None

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.use_local_siglip = False
    runtime.retail_price_provider = _NoRetailPriceProvider()  # type: ignore[assignment]

    class OpenRouter:
        prompts: list[str] = []

        def call_role(self, _role: str, prompt: str, **_kwargs: object) -> SimpleNamespace:
            self.prompts.append(prompt)
            return SimpleNamespace(
                data={
                    "brand": "Burberry",
                    "category": "코트",
                    "size": "XL",
                    "gender_target": "UNISEX",
                    "title": "버버리 체크 코트",
                    "seo_title": "버버리 체크 코트",
                    "condition": "사용감 적음",
                    "condition_notes": "양호",
                    "visual_condition_grade": "A",
                    "condition_signals": [],
                    "garment_season": "ALL_SEASON",
                    "market_tier": "MAINSTREAM",
                    "color": "",
                    "material": "",
                    "measurements": None,
                    "measurement_source": "none",
                    "item_comment": "체크 패턴이 돋보이는 코트입니다. 단정한 실루엣입니다.",
                    "styling": "셔츠와 함께 연출하기 좋습니다.",
                    "description": "상태 좋은 코트입니다.",
                    "hashtags": [],
                    "search_keywords": ["버버리 코트"],
                    "ai_suggested_price": 35_000,
                },
                usage_id="usage-manual-lock",
            )

    class MarketProvider:
        calls: list[dict[str, object]] = []

        def estimate(self, **kwargs: object) -> BunjangPriceEstimate:
            self.calls.append(kwargs)
            return BunjangPriceEstimate()

    client = OpenRouter()
    provider = MarketProvider()
    runtime.openrouter_client = client
    runtime.bunjang_price_client = provider

    runtime.save_studio_sku(
        brand_sku_id,
        brand_sku.lock_version,
        {
            "brand": "DAKS",
            "attributes": {"model_line": "MEXICO 66 NM", "style_code": "1183C522-200"},
        },
    )
    runtime.save_studio_sku(
        gender_sku_id,
        gender_sku.lock_version,
        {"gender_target": "KIDS"},
    )
    assert runtime.analyze_sku(brand_sku_id) == (brand_sku_id,)
    assert runtime.analyze_sku(gender_sku_id) == (gender_sku_id,)

    updated_brand = repository.get_sku(brand_sku_id)
    updated_gender = repository.get_sku(gender_sku_id)
    assert updated_brand is not None and updated_brand.brand == "DAKS"
    assert updated_gender is not None and updated_gender.gender_target == GenderTarget.KIDS
    assert updated_brand.attributes["manual_locked_fields"] == [
        "brand", "model_line", "style_code"
    ]
    assert updated_gender.attributes["manual_locked_fields"] == ["gender_target"]
    assert "[사용자 확정 값 — 절대 변경 금지] 브랜드=DAKS" in client.prompts[0]
    assert "모델명/라인=MEXICO 66 NM" in client.prompts[0]
    assert "품번=1183C522-200" in client.prompts[0]
    assert "[사용자 확정 값 — 절대 변경 금지] 성별=KIDS" in client.prompts[1]
    assert provider.calls[0]["brand"] == "DAKS"
    assert provider.calls[0]["model_line"] == "MEXICO 66 NM"
    assert provider.calls[0]["style_code"] == "1183C522-200"
    assert provider.calls[1]["gender_target"] == "KIDS"


def test_default_studio_flow_uses_flash_lite_and_skips_local_gpu_and_reclassification(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    _write_photo(tmp_path / "capture_20260101_120000_front.jpg")
    _write_photo(tmp_path / "capture_20260101_120030_back.jpg")

    class GpuMustNotRun:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def perceive_product(self, _paths: object) -> object:
            self.calls.append("perceive_product")
            raise AssertionError("default mode must not load local SigLIP")

        def classify_shots(self, _paths: object) -> object:
            self.calls.append("classify_shots")
            raise AssertionError("default mode must not load local SigLIP")

    class FlashLiteClient:
        def __init__(self) -> None:
            self.classification_calls: list[tuple[list[Path], object]] = []
            self.roles: list[str] = []

        def classify_shots(
            self, paths: object, *, bucket: object = BudgetBucket.INTAKE
        ) -> dict[str, str]:
            chunk = [Path(str(path)) for path in paths]  # type: ignore[union-attr]
            self.classification_calls.append((chunk, bucket))
            return {
                str(path): ("FRONT" if index == 0 else "BACK")
                for index, path in enumerate(chunk)
            }

        def call_role(
            self, role: str, _prompt: str, **_kwargs: object
        ) -> SimpleNamespace:
            self.roles.append(role)
            return SimpleNamespace(
                data={
                    "seo_title": "플래시라이트 테스트 코트 M",
                    "brand": "Flash Brand",
                    "category": "코트",
                    "size": "M",
                    "gender_target": "WOMEN",
                    "condition": "사용감 적음",
                    "visual_condition_grade": "A",
                    "condition_signals": ["소매 미세 사용감"],
                    "garment_season": "ALL_SEASON",
                    "market_tier": "MAINSTREAM",
                    "color": "네이비",
                    "material": "울",
                    "measurements": None,
                    "measurement_source": "none",
                    "description": "상태 좋은 테스트 코트입니다.",
                    "ai_suggested_price": 39_000,
                },
                usage_id="usage-flash-lite",
            )

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "media")
    gpu = GpuMustNotRun()
    client = FlashLiteClient()
    runtime.gpu_worker = gpu
    runtime.openrouter_client = client
    runtime.use_local_siglip = False
    runtime.retail_price_provider = _NoRetailPriceProvider()  # type: ignore[assignment]

    imported = runtime.import_studio_folder(tmp_path)

    assert len(imported.created_sku_ids) == 1
    sku_id = imported.created_sku_ids[0]
    media = SkuRepository(ledger_db).list_media(sku_id)
    assert [item.shot_type for item in media] == [ShotType.FRONT, ShotType.BACK]
    assert len(client.classification_calls) == 1
    assert client.classification_calls[0][1] == BudgetBucket.INTAKE
    assert gpu.calls == []

    assert runtime.analyze_studio_skus((sku_id,)) == (sku_id,)

    # Persisted shot types are reused: analysis must not pay for classification twice.
    assert len(client.classification_calls) == 1
    assert client.roles == ["writing"]
    assert gpu.calls == []
    updated = SkuRepository(ledger_db).get_sku(sku_id)
    assert updated is not None
    assert updated.state == SkuState.ANALYZED
    assert updated.brand == "Flash Brand"
    assert updated.base_list_price_krw == 39_000
    price_evidence = updated.attributes["bunjang_price_evidence"]
    assert price_evidence["p25_krw"] == 0
    assert price_evidence["p50_krw"] == 0
    assert price_evidence["p75_krw"] == 0
    assert price_evidence["recent_sold_count"] == 0


def test_import_studio_folder_uses_local_siglip_only_when_opted_in(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    _write_photo(tmp_path / "capture_20260101_130000_front.jpg")
    _write_photo(tmp_path / "capture_20260101_130030_back.jpg")

    class LocalSiglip:
        def __init__(self) -> None:
            self.calls = 0

        def classify_shots(self, paths: object) -> object:
            self.calls += 1
            return tuple(
                (Path(str(path)), ShotType.FRONT if index == 0 else ShotType.BACK, 0.9)
                for index, path in enumerate(paths)  # type: ignore[union-attr]
            )

        def perceive_product(self, _paths: object) -> object:
            raise AssertionError("folder import must not run product perception")

    class RemoteMustNotRun:
        def classify_shots(self, _paths: object, **_kwargs: object) -> object:
            raise AssertionError("opted-in local import must not call OpenRouter")

        def call_role(self, *_args: object, **_kwargs: object) -> object:
            raise AssertionError("folder import must not run catalog analysis")

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "media")
    gpu = LocalSiglip()
    runtime.gpu_worker = gpu
    runtime.openrouter_client = RemoteMustNotRun()
    runtime.use_local_siglip = True

    imported = runtime.import_studio_folder(tmp_path)

    assert len(imported.created_sku_ids) == 1
    media = SkuRepository(ledger_db).list_media(imported.created_sku_ids[0])
    assert [item.shot_type for item in media] == [ShotType.FRONT, ShotType.BACK]
    assert gpu.calls == 1


def test_auto_regroup_button_splits_filename_timestamp_groups_and_liquidates_source(
    qapp: object, ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    capture_names = (
        "photo_20261130_174658_a.jpg",
        "photo_20261130_174740_b.jpg",
        "photo_20261130_175100_c.jpg",
        "photo_20261130_175140_d.jpg",
    )
    photos = tuple(_write_photo(tmp_path / name) for name in capture_names)
    source_id = _create_photographed_sku(ledger_db, "REGROUP", photos)
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        regroup_command=runtime.regroup_studio_sku,
    )
    messages: list[str] = []
    workspace.status_message.connect(messages.append)

    workspace.regroup_button.click()
    _wait_for_background_task(workspace)

    repository = SkuRepository(ledger_db)
    regrouped = [
        sku for sku in workspace._skus
        if sku.sku_id != source_id and sku.state == SkuState.PHOTOGRAPHED
    ]
    assert len(regrouped) == 2
    assert [len(repository.list_media(sku.sku_id)) for sku in regrouped] == [2, 2]
    assert repository.get_sku(source_id).state == SkuState.LIQUIDATED  # type: ignore[union-attr]
    assert messages[-1] == "자동 재분할 완료 · 2벌 생성, 기존 묶음 상품 폐기"
    workspace.close()


def test_unlisted_reconcile_stays_in_work_queue_and_can_be_released_and_deleted(
    qapp: object, ledger_db: LedgerDatabase
) -> None:
    sku_id = _create_photographed_sku(ledger_db, "RECONCILE-HOLD")
    uow = LedgerUnitOfWork(ledger_db)
    uow.transition_sku_state(
        sku_id,
        SkuState.ANALYZED,
        event_type="TEST_ANALYZED",
        actor="test",
    )
    listings = ListingRepository(ledger_db)
    listing = listings.create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BUNJANG,
        listed_price_krw=25_000,
        listing_status=ListingStatus.RECONCILE_REQUIRED,
        error_detail="submission verification timed out",
    )
    outbox_job, _created = OutboxRepository(ledger_db).enqueue(
        idempotency_key=f"publish:{listing.listing_id}",
        job_type=OutboxJobType.PUBLISH,
        sku_id=sku_id,
        channel_code=ChannelCode.BUNJANG,
        listing_id=listing.listing_id,
        payload={"dry_run": False},
    )
    with ledger_db.write_transaction() as conn:
        conn.execute(
            "UPDATE outbox_jobs SET status = 'RECONCILE_REQUIRED' WHERE job_id = ?;",
            (outbox_job.job_id,),
        )

    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    workspace.resize(1100, 700)
    workspace.show()
    QTest.qWait(20)
    assert any(
        workspace.inventory_list.item(row).data(256) == sku_id
        for row in range(workspace.inventory_list.count())
    )
    assert "출고 확인 필요" in workspace.inventory_cards[sku_id].state_label.toolTip()
    assert workspace.state_filter.currentData() == "UNLISTED"
    assert any(
        workspace.inventory_list.item(row).data(256) == sku_id
        for row in range(workspace.inventory_list.count())
    )

    repository = SkuRepository(ledger_db)
    assert repository.release_unlisted_reconcile(
        sku_id, ChannelCode.BUNJANG, listing_id=listing.listing_id
    ) == 2
    assert listings.list_for_sku(sku_id) == []
    assert OutboxRepository(ledger_db).list_jobs(sku_id=sku_id) == []
    assert repository.get_sku(sku_id).state == SkuState.ANALYZED  # type: ignore[union-attr]
    assert uow.delete_or_liquidate_sku(
        sku_id, actor="test", reason="verified_unlisted"
    ) == "deleted"
    assert repository.get_sku(sku_id) is None
    workspace.close()
    _ = qapp


def test_studio_refresh_and_delete_preserve_scroll_and_neighbor_selection(
    qapp: object,
    ledger_db: LedgerDatabase,
    monkeypatch: object,
) -> None:
    uow = LedgerUnitOfWork(ledger_db)
    repository = SkuRepository(ledger_db)
    sku_ids = [
        uow.register_sku(
            sku_code=f"NN-SCROLL-{index:03d}",
            content_uid=f"scroll-content-{index:03d}",
            title=f"Scroll item {index:03d}",
        ).sku_id
        for index in range(20)
    ]
    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        save_command=lambda sku_id, version, fields: repository.update_sku(
            sku_id, expected_lock_version=version, **fields
        ),
    )
    workspace.resize(1000, 360)
    workspace.show()
    QTest.qWait(30)
    row = 9
    workspace.inventory_list.setCurrentRow(row)
    scrollbar = workspace.inventory_list.verticalScrollBar()
    scrollbar.setValue(min(420, scrollbar.maximum()))
    before_save_scroll = scrollbar.value()
    workspace.save_current()
    QTest.qWait(20)
    assert workspace.inventory_list.currentRow() == row
    assert scrollbar.value() == min(before_save_scroll, scrollbar.maximum())

    previous_scroll = scrollbar.value()
    workspace.inventory_list.setCurrentRow(row)
    target_scroll = scrollbar.value()
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    workspace.delete_selected_skus()
    QTest.qWait(20)
    assert workspace.inventory_list.count() == len(sku_ids) - 1
    assert workspace.inventory_list.currentRow() == row
    assert workspace.inventory_list.currentItem().data(256) == sku_ids[row + 1]
    assert scrollbar.value() == min(target_scroll, scrollbar.maximum())
    assert scrollbar.value() > 0
    assert previous_scroll >= 0
    workspace.close()
    _ = qapp


def test_premium_tryon_button_requires_explicit_cost_confirmation_and_cancel_skips_api(
    qapp: object, ledger_db: LedgerDatabase, tmp_path: Path, monkeypatch: object
) -> None:
    photo = _write_photo(tmp_path / "premium-cancel.jpg")
    _create_photographed_sku(ledger_db, "PREMIUM-CANCEL", (photo,))
    calls: list[str] = []
    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        tryon_command=lambda sku_id: calls.append(sku_id),
        show_vton_controls=True,
    )
    messages: list[str] = []
    workspace.status_message.connect(messages.append)
    confirmation_texts: list[str] = []

    def ask(
        _parent: object, _title: str, text: str, *_args: object, **_kwargs: object
    ) -> object:
        confirmation_texts.append(text)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", ask)  # type: ignore[attr-defined]
    assert workspace.vton_button.text() == "👗 프리미엄 착샷 (선택 1벌)"

    workspace.vton_button.click()

    assert confirmation_texts == [
        "선택한 상품 1벌에만 상업용 FASHN 모델 착샷을 생성합니다.\n"
        "예상 비용: 약 $0.075 (약 100원)\n\n"
        "진행하시겠습니까?"
    ]
    assert calls == []
    assert workspace._active_task is None
    assert messages[-1] == "프리미엄 착샷 생성을 취소했습니다."
    workspace.close()
    _ = qapp


def test_premium_tryon_approval_runs_only_the_selected_single_item(
    qapp: object, ledger_db: LedgerDatabase, tmp_path: Path, monkeypatch: object
) -> None:
    first_photo = _write_photo(tmp_path / "premium-first.jpg")
    second_photo = _write_photo(tmp_path / "premium-second.jpg")
    first_id = _create_photographed_sku(ledger_db, "PREMIUM-A", (first_photo,))
    _create_photographed_sku(ledger_db, "PREMIUM-B", (second_photo,))
    calls: list[str] = []

    def fake_tryon(sku_id: str) -> tuple[str, ...]:
        calls.append(sku_id)
        return ()

    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        tryon_command=fake_tryon,
        show_vton_controls=True,
    )
    target_row = next(
        row
        for row in range(workspace.inventory_list.count())
        if workspace.inventory_list.item(row).data(256) == first_id
    )
    workspace.inventory_list.setCurrentRow(target_row)
    monkeypatch.setattr(  # type: ignore[attr-defined]
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )

    workspace.vton_button.click()
    _wait_for_background_task(workspace)

    assert calls == [first_id]
    workspace.close()
    _ = qapp


def test_filmstrip_shows_numbered_thumbnails_without_tags_or_filenames(
    qapp: object, ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    paths = tuple(
        _write_photo(tmp_path / f"hidden-front-{index}.jpg") for index in range(3)
    )
    _create_photographed_sku(ledger_db, "FILMSTRIP", paths)
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    workspace.show()
    QTest.qWait(10)

    assert workspace.filmstrip.viewMode() == QListWidget.ViewMode.IconMode
    assert workspace.filmstrip.height() >= 112
    assert [workspace.filmstrip.item(row).text() for row in range(3)] == [
        "1",
        "2",
        "3",
    ]
    visible_texts: list[str] = []
    first_widget = workspace.filmstrip.itemWidget(workspace.filmstrip.item(0))
    assert first_widget is not None
    for row in range(3):
        item = workspace.filmstrip.item(row)
        widget = workspace.filmstrip.itemWidget(item)
        assert widget is not None
        number = widget.findChild(QLabel, "filmstripNumber")
        image_label = widget.findChild(QLabel, "filmstripThumbnailImage")
        assert number is not None and number.text() == str(row + 1)
        assert image_label is not None
        pixmap = image_label.pixmap()
        assert pixmap is not None
        assert pixmap.width() >= 88 and pixmap.height() >= 88
        visible_texts.extend(label.text() for label in widget.findChildren(QLabel))
    visible_texts.extend(
        workspace.filmstrip.item(row).text() for row in range(3)
    )
    combined = " ".join(visible_texts)
    for forbidden in ("정면", "후면", "DETAIL", "hidden-front"):
        assert forbidden not in combined
    assert bool(first_widget.property("selected"))
    workspace.close()
    _ = qapp


def test_completed_lookbook_is_selected_as_primary_in_workspace(
    qapp: object, ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    original = _write_photo(tmp_path / "lookbook-source.jpg")
    sku_id = _create_photographed_sku(ledger_db, "LOOKBOOK-PRIMARY", (original,))
    repository = SkuRepository(ledger_db)
    generated_path = _write_photo(tmp_path / "lookbook-generated.jpg")
    lookbook = repository.add_media(
        sku_id=sku_id,
        original_path=str(generated_path),
        original_sha256=hashlib.sha256(generated_path.read_bytes()).hexdigest(),
        media_role=MediaRole.STUDIO_VTON,
        shot_type=ShotType.FRONT,
        sort_order=0,
        studio_path=str(generated_path),
        is_primary=True,
    )
    existing = repository.list_media(sku_id)
    repository.reorder_media(
        sku_id,
        (
            lookbook.media_id,
            *(
                item.media_id
                for item in sorted(
                    (item for item in existing if item.media_id != lookbook.media_id),
                    key=lambda item: (item.sort_order, item.media_id),
                )
            ),
        ),
    )

    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    workspace._finish_studio((str(generated_path),))

    assert workspace._selected_media is not None
    assert workspace._selected_media.media_id == lookbook.media_id
    assert workspace._selected_media.is_primary is True
    assert workspace._preview_mode == "vton"
    assert workspace._media_preview_path(workspace._selected_media) == str(generated_path)
    assert workspace._media_thumbnail_path(workspace._selected_media) == str(
        generated_path
    )
    current = workspace.filmstrip.currentItem()
    assert current is not None
    assert current.data(256) == lookbook.media_id
    workspace.close()
    _ = qapp


def test_filmstrip_and_inventory_show_cutouts_instead_of_replaced_originals(
    qapp: object, ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    front = _write_photo(tmp_path / "front.jpg")
    back = _write_photo(tmp_path / "back.jpg")
    detail = _write_photo(tmp_path / "detail.jpg")
    sku_id = _create_photographed_sku(ledger_db, "CUTOUT-DEDUP", (front, back, detail))
    repository = SkuRepository(ledger_db)
    originals = repository.list_media(sku_id)
    repository.update_media(originals[1].media_id, shot_type=ShotType.BACK)
    studio_dir = tmp_path / "studio"
    studio_dir.mkdir()
    cutout_paths = []
    for index, (shot_type, source) in enumerate(
        ((ShotType.FRONT, front), (ShotType.BACK, back))
    ):
        cutout = studio_dir / source.name
        Image.new("RGB", (80, 40), (10 + index * 40, 20, 30)).save(
            cutout, format="JPEG"
        )
        cutout_paths.append(cutout)
        repository.add_media(
            sku_id=sku_id,
            original_path=str(cutout),
            original_sha256=hashlib.sha256(cutout.read_bytes()).hexdigest(),
            shot_type=shot_type,
            media_role=MediaRole.STUDIO_SHADOW,
            sort_order=0 if shot_type == ShotType.FRONT else 1,
            is_primary=shot_type == ShotType.FRONT,
        )
    front_shadow = next(
        item
        for item in repository.list_media(sku_id)
        if item.media_role == MediaRole.STUDIO_SHADOW
        and item.shot_type == ShotType.FRONT
    )
    back_shadow = next(
        item
        for item in repository.list_media(sku_id)
        if item.media_role == MediaRole.STUDIO_SHADOW
        and item.shot_type == ShotType.BACK
    )

    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]

    assert workspace.filmstrip.count() == 3
    assert workspace.inventory_cards[sku_id].photo_count_label.text() == "사진 3장"
    assert workspace.filmstrip.item(0).data(256) == front_shadow.media_id
    assert workspace.filmstrip.item(1).data(256) == back_shadow.media_id
    assert workspace.filmstrip.item(2).data(256) == originals[2].media_id
    assert len(repository.list_media(sku_id)) == 5
    assert workspace._selected_media is not None
    assert workspace._media_preview_path(workspace._selected_media) == str(front)
    assert workspace._media_thumbnail_path(workspace._selected_media) == str(
        cutout_paths[0]
    )

    workspace.compare_button.click()
    assert workspace._preview_mode == "studio"
    assert workspace._selected_media is not None
    assert workspace._media_preview_path(workspace._selected_media) == str(
        cutout_paths[0]
    )
    workspace.move_selected_media(1)
    assert [
        workspace.filmstrip.item(row).data(256)
        for row in range(workspace.filmstrip.count())
    ][:2] == [back_shadow.media_id, front_shadow.media_id]
    reordered = repository.list_media(sku_id)
    assert {item.media_id for item in reordered} >= {
        originals[0].media_id,
        originals[1].media_id,
    }
    assert sum(item.is_primary for item in reordered) == 1
    workspace.close()
    _ = qapp


def test_studio_all_requires_both_front_and_back_cutouts(
    qapp: object, ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    front = _write_photo(tmp_path / "skip-front.jpg")
    back = _write_photo(tmp_path / "skip-back.jpg")
    sku_id = _create_photographed_sku(ledger_db, "SKIP-FRONT-BACK", (front, back))
    repository = SkuRepository(ledger_db)
    originals = repository.list_media(sku_id)
    repository.update_media(originals[1].media_id, shot_type=ShotType.BACK)
    front_shadow = _write_photo(tmp_path / "skip-front-shadow.jpg")
    repository.add_media(
        sku_id=sku_id,
        original_path=str(front_shadow),
        original_sha256=hashlib.sha256(front_shadow.read_bytes()).hexdigest(),
        media_role=MediaRole.STUDIO_SHADOW,
        shot_type=ShotType.FRONT,
        sort_order=0,
        studio_path=str(front_shadow),
    )
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]

    assert not workspace._has_studio_shadow(sku_id)

    back_shadow = _write_photo(tmp_path / "skip-back-shadow.jpg")
    repository.add_media(
        sku_id=sku_id,
        original_path=str(back_shadow),
        original_sha256=hashlib.sha256(back_shadow.read_bytes()).hexdigest(),
        media_role=MediaRole.STUDIO_SHADOW,
        shot_type=ShotType.BACK,
        sort_order=1,
        studio_path=str(back_shadow),
    )
    assert workspace._has_studio_shadow(sku_id)
    workspace.close()
    _ = qapp


def test_render_studio_sku_persists_standard_media_order(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    photos = tuple(
        _write_photo(tmp_path / f"studio-order-{index}.jpg") for index in range(6)
    )
    sku_id = _create_photographed_sku(ledger_db, "STUDIO-ORDER", photos)
    repository = SkuRepository(ledger_db)
    media = repository.list_media(sku_id)
    assignments = (
        (ShotType.FRONT, 2),
        (ShotType.BACK, 5),
        (ShotType.DETAIL, 0),
        (ShotType.TAG, 4),
        (ShotType.DEFECT, 1),
        (ShotType.ETC, 3),
    )
    for item, (shot_type, sort_order) in zip(media, assignments, strict=True):
        repository.update_media(
            item.media_id, shot_type=shot_type, sort_order=sort_order
        )

    class FakeStudioWorker:
        def render_studio_assets(
            self,
            sku_id: str,
            paths: object,
            spec: StudioPipelineSpec,
            *,
            timeout_sec: float | None = None,
        ) -> StudioAssetBundle:
            spec.output_dir.mkdir(parents=True, exist_ok=True)
            results = []
            for index, raw_path in enumerate(paths):
                source = Path(str(raw_path))
                output = spec.output_dir / f"{source.stem}-studio.jpg"
                Image.new("RGB", (80, 40), (80 + index * 120, 200, 200)).save(
                    output, format="JPEG"
                )
                results.append(
                    StudioRenderResult(
                        output_image_path=output,
                        output_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
                        media_role=MediaRole.STUDIO_SHADOW,
                        plugin_id="fake-studio",
                        tier=GPUTier.TIER_B_STUDIO,
                    )
                )
            return StudioAssetBundle(
                sku_id=sku_id,
                studio_results=tuple(results),
                vton_outcome=VtonRenderOutcome(succeeded=False, skipped=True),
            )

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "media")
    runtime.gpu_worker = FakeStudioWorker()

    created = runtime.render_studio_sku(sku_id, "shadow")

    assert len(created) == 2
    refreshed = repository.list_media(sku_id)
    originals = [item for item in refreshed if item.media_role == MediaRole.ORIGINAL]
    assert [item.shot_type for item in originals] == [
        ShotType.FRONT,
        ShotType.BACK,
        ShotType.DETAIL,
        ShotType.TAG,
        ShotType.ETC,
        ShotType.DEFECT,
    ]
    assert [item.sort_order for item in originals] == list(range(6))
    shadows = [
        item for item in refreshed if item.media_role == MediaRole.STUDIO_SHADOW
    ]
    assert [item.shot_type for item in shadows] == [ShotType.FRONT, ShotType.BACK]
    assert shadows[0].is_primary
    assert [item.sort_order for item in shadows] == [0, 1]
    assert sum(item.is_primary for item in refreshed) == 1


def test_studio_readiness_badges_ai_recommended_price_and_primary_reorder(
    qapp: object, ledger_db: object, tmp_path: Path
) -> None:
    photos = tuple(
        _write_photo(tmp_path / f"readiness-{index}.jpg") for index in range(3)
    )
    sku_id = _create_photographed_sku(ledger_db, "READINESS", photos)
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku = repository.get_sku(sku_id)
    assert sku is not None
    repository.update_sku(
        sku_id,
        expected_lock_version=sku.lock_version,
        title="[M] 테스트 코트 네이비",
        seo_title="[M] 테스트 코트 네이비",
        category="코트",
        gender_target=GenderTarget.WOMEN,
        color="네이비",
        description="네이비 색상의 기본 코트입니다.",
        attributes={"ai_suggested_price_krw": 42_000},
    )
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]

    assert "등록 준비됨" in workspace.bunjang_readiness_label.text()
    assert "등록 준비됨" in workspace.fruits_readiness_label.text()
    assert workspace.ai_price_button.isEnabled()
    workspace.ai_price_button.click()
    assert workspace.price_input.value() == 42_000

    original_media = repository.list_media(sku_id)
    selected = original_media[-1]
    workspace.filmstrip.setCurrentRow(len(original_media) - 1)
    workspace.set_primary_button.click()

    reordered = repository.list_media(sku_id)
    assert reordered[0].media_id == selected.media_id
    assert reordered[0].is_primary
    assert reordered[0].sort_order == 0
    assert all(Path(item.original_path).is_file() for item in reordered)
    workspace.filmstrip.setCurrentRow(0)
    workspace.move_media_down_button.click()
    moved = repository.list_media(sku_id)
    assert moved[0].media_id != selected.media_id
    assert moved[0].is_primary
    assert moved[1].media_id == selected.media_id
    assert any(
        event.event_type == "SKU_MEDIA_PRIMARY_CHANGED"
        for event in LedgerUnitOfWork(ledger_db).list_events(sku_id)  # type: ignore[arg-type]
    )

    current = repository.get_sku(sku_id)
    assert current is not None
    repository.update_sku(
        sku_id,
        expected_lock_version=current.lock_version,
        title="테스트 코트",
        seo_title="테스트 코트",
        brand="",
        color="",
        description="기본 형태의 코트입니다.",
    )
    workspace.refresh()
    assert "필수 누락: 색상, 브랜드" in workspace.fruits_readiness_label.text()

    current = repository.get_sku(sku_id)
    assert current is not None
    repository.update_sku(
        sku_id,
        expected_lock_version=current.lock_version,
        title="[130] 테스트 바람막이 아동복 > 아우터 > 바람막이/방풍자켓 상세 설명",
    )
    workspace.refresh()
    assert "상품명(40자 초과)" in workspace.bunjang_readiness_label.text()
    workspace.close()
    _ = qapp


def test_delete_selected_photo_updates_order_count_and_blocks_last_photo(
    qapp: object, ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    paths = tuple(
        _write_photo(tmp_path / f"delete-photo-{index}.jpg") for index in range(3)
    )
    sku_id = _create_photographed_sku(ledger_db, "PHOTO-DELETE", paths)
    repository = SkuRepository(ledger_db)
    original_ids = [media.media_id for media in repository.list_media(sku_id)]
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    messages: list[str] = []
    workspace.status_message.connect(messages.append)
    assert workspace.delete_photo_button.text() == "🗑 선택 사진 삭제"

    workspace.filmstrip.setCurrentRow(1)
    workspace.delete_photo_button.click()

    remaining = repository.list_media(sku_id)
    assert [media.media_id for media in remaining] == [
        original_ids[0],
        original_ids[2],
    ]
    assert [media.sort_order for media in remaining] == [1, 2]
    assert [workspace.filmstrip.item(row).text() for row in range(2)] == ["1", "2"]
    card = workspace.inventory_cards[sku_id]
    assert card.photo_count_label.text() == "사진 2장"
    assert workspace._selected_media is not None
    assert workspace._selected_media.media_id == original_ids[2]
    assert messages[-1] == "사진 1장을 삭제했습니다. (남은 2장)"
    assert any(
        event.event_type == "SKU_MEDIA_DELETED"
        for event in LedgerUnitOfWork(ledger_db).list_events(sku_id)  # type: ignore[arg-type]
    )

    workspace.filmstrip.setFocus()
    workspace.filmstrip.setCurrentRow(0)
    QTest.keyClick(workspace.filmstrip, Qt.Key.Key_Delete)

    remaining = repository.list_media(sku_id)
    assert len(remaining) == 1
    assert remaining[0].sort_order == 1
    assert remaining[0].is_primary
    assert [workspace.filmstrip.item(0).text()] == ["1"]
    assert workspace.inventory_cards[sku_id].photo_count_label.text() == "사진 1장"

    workspace.delete_photo_button.click()

    assert len(repository.list_media(sku_id)) == 1
    assert messages[-1] == "최소 1장의 사진이 필요합니다"
    assert workspace.filmstrip.count() == 1
    workspace.close()
    _ = qapp


def test_sku_progress_shows_only_active_card_and_hides_on_completion(
    qapp: object, ledger_db: LedgerDatabase, tmp_path: Path, monkeypatch: object
) -> None:
    first_photo = _write_photo(tmp_path / "progress-first.jpg")
    second_photo = _write_photo(tmp_path / "progress-second.jpg")
    first_id = _create_photographed_sku(ledger_db, "PROGRESS-A", (first_photo,))
    second_id = _create_photographed_sku(ledger_db, "PROGRESS-B", (second_photo,))
    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        analyze_command=lambda sku_ids: sku_ids,
    )
    monkeypatch.setattr(  # type: ignore[attr-defined]
        QMessageBox, "information", lambda *_args, **_kwargs: None
    )
    observed: list[tuple[str, str, tuple[str, ...]]] = []

    def record(sku_id: str, label: str) -> None:
        busy = tuple(
            sorted(
                candidate_id
                for candidate_id, card in workspace.inventory_cards.items()
                if card.is_busy
            )
        )
        observed.append((sku_id, label, busy))

    workspace.sku_progress.connect(record)
    workspace._run_analysis((first_id, second_id))
    _wait_for_background_task(workspace)

    starts = [
        (sku_id, label)
        for sku_id, label, _busy in observed
        if label
    ]
    assert starts == [
        (first_id, "AI 분석 중..."),
        (second_id, "AI 분석 중..."),
    ]
    for sku_id, label, busy in observed:
        assert busy == ((sku_id,) if label else ())
    assert all(
        not card.is_busy for card in workspace.inventory_cards.values()
    )
    assert workspace.progress_bar.isHidden()

    failed = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        analyze_command=lambda _sku_ids: (_ for _ in ()).throw(
            RuntimeError("analysis failed")
        ),
    )
    monkeypatch.setattr(  # type: ignore[attr-defined]
        QMessageBox, "information", lambda *_args, **_kwargs: None
    )
    failed._run_analysis((first_id,))
    _wait_for_background_task(failed)

    assert not failed.inventory_cards[first_id].is_busy
    assert failed.progress_bar.isHidden()
    workspace.close()
    failed.close()
    _ = qapp


def test_analysis_batch_isolates_sku_errors_and_refreshes_saved_review_data(
    qapp: object, ledger_db: LedgerDatabase, monkeypatch: object
) -> None:
    sku_ids = tuple(
        _create_photographed_sku(ledger_db, f"ANALYSIS-BATCH-{index}")
        for index in range(3)
    )
    repository = SkuRepository(ledger_db)
    processed: list[str] = []
    active = 0
    peak_active = 0
    active_lock = Lock()
    popups: list[str] = []

    def analyze(batch: tuple[str, ...]) -> tuple[str, ...]:
        nonlocal active, peak_active
        sku_id = batch[0]
        processed.append(sku_id)
        with active_lock:
            active += 1
            peak_active = max(peak_active, active)
        time.sleep(0.03)
        if sku_id == sku_ids[1]:
            with active_lock:
                active -= 1
            raise RuntimeError("analysis unavailable")
        current = repository.get_sku(sku_id)
        assert current is not None
        repository.update_sku(
            sku_id,
            expected_lock_version=current.lock_version,
            title=f"분석 완료 {sku_id}",
            brand="실시간 브랜드",
            base_list_price_krw=45_000,
            description="실시간 저장 본문",
            attributes={
                **current.attributes,
                "ai_suggested_price_krw": 45_000,
                "hashtags": ["#실시간", "#업데이트"],
                "bunjang_price_evidence": {
                    "recommended_krw": 45_000,
                    "sample_count": 3,
                    "source": "bunjang_live",
                    "min_krw": 30_000,
                    "max_krw": 55_000,
                    "platforms_used": ["bunjang"],
                },
            },
        )
        with active_lock:
            active -= 1
        return (sku_id,)

    monkeypatch.setattr(  # type: ignore[attr-defined]
        QMessageBox,
        "information",
        lambda _parent, _title, message: popups.append(message),
    )
    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        analyze_command=analyze,
    )
    workspace.inventory_list.setCurrentRow(
        _workspace_row_for_sku(workspace, sku_ids[2])
    )
    messages: list[str] = []
    realtime: list[tuple[str, str]] = []
    workspace.status_message.connect(messages.append)
    workspace.sku_analysis_saved.connect(
        lambda sku_id: realtime.append(
            (sku_id, workspace.inventory_cards[sku_id].title_label.text())
        )
    )

    workspace._run_analysis(sku_ids)
    _wait_for_background_task(workspace)

    assert set(processed) == set(sku_ids)
    assert {sku_id for sku_id, _title in realtime} == {sku_ids[0], sku_ids[2]}
    assert peak_active >= 2
    assert all("분석 완료" in title for _sku_id, title in realtime)
    assert workspace.inventory_cards[sku_ids[0]].title_label.text().startswith("분석 완료")
    assert workspace.inventory_cards[sku_ids[2]].title_label.text().startswith("분석 완료")
    assert workspace._current_sku is not None
    assert workspace._current_sku.sku_id == sku_ids[2]
    assert workspace.title_input.text().startswith("분석 완료")
    assert workspace.brand_input.text() == "실시간 브랜드"
    assert workspace.price_input.value() == 45_000
    assert workspace.price_evidence_label.text().startswith("번개 시세")
    assert workspace.description_input.toPlainText() == "실시간 저장 본문"
    assert workspace.tags_label.text() == "#실시간 · #업데이트"
    assert "성공 2건 · 실패 1건" in messages[-1]
    assert "RuntimeError: analysis unavailable (1건)" in messages[-1]
    assert popups == [messages[-1]]
    assert workspace.progress_label.text().startswith(
        "AI 분석 완료 · 성공 2건 · 실패 1건"
    )
    workspace.close()
    _ = qapp


def test_inventory_multiselect_supports_extended_selection_and_ctrl_a(
    qapp: object, ledger_db: object
) -> None:
    for suffix in ("MULTI-A", "MULTI-B", "MULTI-C", "MULTI-D"):
        _create_photographed_sku(ledger_db, suffix)
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    workspace.show()
    QTest.qWait(10)
    inventory = workspace.inventory_list
    assert inventory.selectionMode() == QListWidget.SelectionMode.ExtendedSelection

    def click_row(
        row: int,
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
    ) -> None:
        rect = inventory.visualItemRect(inventory.item(row))
        assert not rect.isEmpty()
        QTest.mouseClick(
            inventory.viewport(),
            Qt.MouseButton.LeftButton,
            modifiers,
            rect.center(),
        )

    click_row(0)
    click_row(2, Qt.KeyboardModifier.ShiftModifier)
    assert len(workspace._selected_ids()) == 3
    click_row(3, Qt.KeyboardModifier.ControlModifier)
    assert len(workspace._selected_ids()) == 4
    click_row(1, Qt.KeyboardModifier.ControlModifier)
    assert len(workspace._selected_ids()) == 3

    inventory.setFocus()
    QTest.keyClick(
        inventory,
        Qt.Key.Key_A,
        Qt.KeyboardModifier.ControlModifier,
    )

    assert len(workspace._selected_ids()) == inventory.count() == 4
    workspace.title_input.setText("focus-safe selection")
    workspace.title_input.setFocus()
    QTest.keyClick(
        workspace.title_input,
        Qt.Key.Key_A,
        Qt.KeyboardModifier.ControlModifier,
    )
    assert workspace.title_input.selectedText() == "focus-safe selection"
    assert len(workspace._selected_ids()) == inventory.count()
    workspace.close()
    _ = qapp


def test_bunjang_selected_and_all_buttons_send_multiple_ready_skus_as_one_batch(
    qapp: object,
    ledger_db: object,
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    sku_ids: list[str] = []
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    uow = LedgerUnitOfWork(ledger_db)  # type: ignore[arg-type]
    for index in range(2):
        sku = uow.register_sku(
            sku_code=f"NN-BULK-UI-{index}",
            content_uid=f"bulk-ui-content-{index}",
            title=f"번개 일괄 {index}",
            brand="테스트",
            size="M",
            category="코트",
            gender_target=GenderTarget.UNISEX,
            base_list_price_krw=20_000 + index * 1_000,
        )
        uow.transition_sku_state(
            sku.sku_id, SkuState.PHOTOGRAPHED, event_type="TEST_PHOTOGRAPHED", actor="test"
        )
        uow.transition_sku_state(
            sku.sku_id, SkuState.ANALYZED, event_type="TEST_ANALYZED", actor="test"
        )
        photo = _write_photo(tmp_path / f"bulk-ui-{index}.jpg")
        repository.add_media(
            sku_id=sku.sku_id,
            original_path=str(photo),
            original_sha256=hashlib.sha256(photo.read_bytes()).hexdigest(),
            shot_type=ShotType.FRONT,
            is_primary=True,
        )
        sku_ids.append(sku.sku_id)

    calls: list[list[str]] = []
    workspace = StudioWorkspace(
        ledger_db,
        bunjang_batch_command=lambda ids, **_kwargs: calls.append(ids) or f"sent {len(ids)}",
    )  # type: ignore[arg-type]
    def run_immediately(label: str, operation: object, handler: object) -> None:
        _ = label
        result = operation(lambda *_args: None)  # type: ignore[operator]
        handler(result)  # type: ignore[operator]

    monkeypatch.setattr(workspace, "_start_background_task", run_immediately)
    try:
        for sku_id in sku_ids:
            workspace._inventory_items[sku_id].setSelected(True)
        workspace._publish_bunjang_selected()
        assert len(calls) == 1 and set(calls[0]) == set(sku_ids)

        monkeypatch.setattr(
            QMessageBox,
            "question",
            lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
        )
        workspace._publish_bunjang_all()
        assert len(calls) == 2 and set(calls[1]) == set(sku_ids)
    finally:
        workspace.close()
    _ = qapp


def test_studio_all_skips_existing_continues_failures_and_updates_busy_card_thumbnail(
    qapp: object,
    ledger_db: object,
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    existing_photo = _write_photo(tmp_path / "batch-existing-original.jpg")
    failed_photo = _write_photo(tmp_path / "batch-failed-original.jpg")
    completed_photo = _write_photo(tmp_path / "batch-completed-original.jpg")
    existing_id = _create_photographed_sku(
        ledger_db, "BATCH-A-EXISTING", (existing_photo,)
    )
    failed_id = _create_photographed_sku(ledger_db, "BATCH-B-FAILED", (failed_photo,))
    completed_id = _create_photographed_sku(
        ledger_db, "BATCH-C-COMPLETED", (completed_photo,)
    )
    repository = SkuRepository(ledger_db)
    existing_shadow = _write_photo(tmp_path / "batch-existing-shadow.jpg")
    repository.add_media(
        sku_id=existing_id,
        original_path=str(existing_shadow),
        original_sha256=hashlib.sha256(existing_shadow.read_bytes()).hexdigest(),
        media_role=MediaRole.STUDIO_SHADOW,
        shot_type=ShotType.FRONT,
        sort_order=1,
        studio_path=str(existing_shadow),
    )

    command_started = Event()
    resume_command = Event()
    calls: list[str] = []
    completed_shadow = _write_photo(tmp_path / "batch-completed-shadow.jpg")

    def cutout(sku_id: str, mode: str) -> tuple[str, ...]:
        assert mode == "shadow"
        calls.append(sku_id)
        if sku_id == failed_id:
            raise RuntimeError("intentional cutout failure")
        assert sku_id == completed_id
        command_started.set()
        assert resume_command.wait(timeout=5)
        repository.add_media(
            sku_id=sku_id,
            original_path=str(completed_shadow),
            original_sha256=hashlib.sha256(completed_shadow.read_bytes()).hexdigest(),
            media_role=MediaRole.STUDIO_SHADOW,
            shot_type=ShotType.FRONT,
            sort_order=1,
            studio_path=str(completed_shadow),
        )
        return (str(completed_shadow),)

    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        studio_command=cutout,
    )
    messages: list[str] = []
    workspace.status_message.connect(messages.append)
    thumbnail_paths: list[str] = []
    import nnos.hud.views.studio_workspace as workspace_module

    original_thumbnail_loader = workspace_module.load_thumbnail_pixmap

    def record_thumbnail(path: str | Path, *, size: int, radius: int) -> QPixmap:
        thumbnail_paths.append(str(path))
        return original_thumbnail_loader(path, size=size, radius=radius)

    monkeypatch.setattr(  # type: ignore[attr-defined]
        workspace_module, "load_thumbnail_pixmap", record_thumbnail
    )
    workspace.studio_all_button.click()

    assert command_started.wait(timeout=5)
    for _ in range(100):
        QTest.qWait(10)
        if workspace.inventory_cards[completed_id].is_busy:
            break
    busy_ids = tuple(
        sku_id for sku_id, card in workspace.inventory_cards.items() if card.is_busy
    )
    assert busy_ids == (completed_id,)
    assert not workspace.inventory_cards[failed_id].is_busy
    resume_command.set()
    _wait_for_background_task(workspace)

    assert calls == [failed_id, completed_id]
    assert all(not card.is_busy for card in workspace.inventory_cards.values())
    assert completed_shadow.as_posix() in {
        Path(path).as_posix() for path in thumbnail_paths
    }
    assert "성공 1건, 스킵 1건, 실패 1건" in messages[-1]
    workspace.close()
    _ = qapp


def test_selected_studio_cutout_processes_only_selected_skus(
    qapp: object,
    ledger_db: object,
    tmp_path: Path,
) -> None:
    selected_ids = tuple(
        _create_photographed_sku(
            ledger_db,
            f"SELECTED-CUTOUT-{index}",
            (_write_photo(tmp_path / f"selected-cutout-{index}.jpg"),),
        )
        for index in range(3)
    )
    calls: list[str] = []
    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        studio_command=lambda sku_id, _mode: calls.append(sku_id),
    )
    target_rows = tuple(
        next(
            row
            for row in range(workspace.inventory_list.count())
            if workspace.inventory_list.item(row).data(256) == sku_id
        )
        for sku_id in selected_ids[:2]
    )
    _select_inventory_rows(workspace, target_rows)

    workspace.cutout_button.click()
    _wait_for_background_task(workspace)

    assert calls == list(selected_ids[:2])
    workspace.close()
    _ = qapp


def test_studio_shows_bunjang_price_evidence_and_applies_final_recommendation(
    qapp: object, ledger_db: object
) -> None:
    sku_id = _create_photographed_sku(ledger_db, "PRICE-EVIDENCE")
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku = repository.get_sku(sku_id)
    assert sku is not None
    repository.update_sku(
        sku_id,
        expected_lock_version=sku.lock_version,
        base_list_price_krw=10_000,
        attributes={
            "ai_suggested_price_krw": 24_000,
            "ai_recommended_price_krw": 24_000,
            "bunjang_price_evidence": {
                "recommended_krw": 24_000,
                "min_krw": 15_000,
                "median_krw": 24_000,
                "max_krw": 38_000,
                "sample_count": 18,
                "query": "테스트 브랜드 코트",
                "source": "bunjang_live",
            },
        },
    )
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]

    assert workspace.price_evidence_label.text() == (
        "번개 시세: 24,000원 (표본 18건 · 15,000~38,000원)"
    )
    workspace.ai_price_button.click()
    assert workspace.price_input.value() == 24_000

    current = repository.get_sku(sku_id)
    assert current is not None
    repository.update_sku(
        sku_id,
        expected_lock_version=current.lock_version,
        attributes={
            "ai_suggested_price_krw": 32_000,
            "ai_recommended_price_krw": 32_000,
            "bunjang_price_evidence": {
                "recommended_krw": 32_000,
                "min_krw": 20_000,
                "median_krw": 32_000,
                "max_krw": 45_000,
                "sample_count": 7,
                "query": "테스트 브랜드 코트",
                "source": "multi_kr_live",
                "platforms_used": ["karrot", "joongna"],
            },
        },
    )
    workspace.refresh()
    assert workspace.price_evidence_label.text() == (
        "당근·중고나라 시세: 32,000원 (표본 7건 · 20,000~45,000원)"
    )

    current = repository.get_sku(sku_id)
    assert current is not None
    repository.update_sku(
        sku_id,
        expected_lock_version=current.lock_version,
        base_list_price_krw=10_000,
        attributes={
            "ai_suggested_price_krw": 25_000,
            "ai_recommended_price_krw": 25_000,
            "bunjang_price_evidence": {
                "recommended_krw": 25_000,
                "min_krw": 0,
                "median_krw": 0,
                "max_krw": 0,
                "sample_count": 0,
                "query": "",
                "source": "global_ai_fallback",
            },
        },
    )
    workspace.refresh()

    assert workspace.price_evidence_label.text() == (
        "글로벌/AI 추정가: 25,000원 (국내 시세 표본 부족 · 해외/아카이브 기준)"
    )
    workspace.ai_price_button.click()
    assert workspace.price_input.value() == 25_000
    workspace.close()
    _ = qapp


def test_analyze_studio_sku_uses_live_bunjang_evidence_and_vintage_guard(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    photo = _write_photo(tmp_path / "market-live.jpg")
    sku_id = _create_photographed_sku(ledger_db, "MARKET-LIVE", (photo,))

    class OpenRouter:
        def call_role(
            self, role: str, _prompt: str, **_kwargs: object
        ) -> SimpleNamespace:
            assert role == "writing"
            return SimpleNamespace(
                data={
                    "seo_title": "테스트 빈티지 코트 M",
                    "brand": "Test Brand",
                    "category": "코트",
                    "size": "M",
                    "gender_target": "WOMEN",
                    "condition": "사용감 적음",
                    "visual_condition_grade": "A",
                    "condition_signals": ["소매 미세 사용감"],
                    "garment_season": "ALL_SEASON",
                    "market_tier": "MAINSTREAM",
                    "color": "네이비",
                    "material": "울",
                    "measurements": None,
                    "measurement_source": "none",
                    "description": "상태 좋은 테스트 코트입니다.",
                    "ai_suggested_price": 50_000,
                    "vintage_tier": "semi_vintage",
                    "vintage_signals": ["1990s"],
                    "features": ["울"],
                    "search_keywords": ["테스트"],
                    "clean_search_query": "테스트브랜드 코트",
                },
                usage_id="usage-market-live",
            )

    class MarketClient:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def estimate(self, **kwargs: object) -> BunjangPriceEstimate:
            self.calls.append(dict(kwargs))
            return BunjangPriceEstimate(
                recommended_krw=12_000,
                min_krw=10_000,
                median_krw=12_000,
                max_krw=14_000,
                sample_count=5,
                sold_count=2,
                query="테스트브랜드 코트",
                source="bunjang_live",
                sample_listings=(
                    {
                        "platform": "bunjang",
                        "status": "sold",
                        "price_krw": 12_000,
                        "title": "테스트브랜드 코트 참고 매물",
                        "url": "https://m.bunjang.co.kr/products/12345",
                        "updated_at_ts": 1_800_000_000.0,
                    },
                ),
            )

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.openrouter_client = OpenRouter()
    runtime.use_local_siglip = False
    runtime.retail_price_provider = _NoRetailPriceProvider()  # type: ignore[assignment]
    market = MarketClient()
    runtime.bunjang_price_client = market  # type: ignore[assignment]

    assert runtime.analyze_studio_skus((sku_id,)) == (sku_id,)

    updated = SkuRepository(ledger_db).get_sku(sku_id)
    assert updated is not None
    assert updated.base_list_price_krw == 12_000
    assert updated.attributes["ai_recommended_price_krw"] == 12_000
    evidence = updated.attributes["bunjang_price_evidence"]
    assert isinstance(evidence, dict)
    assert evidence["source"] == "bunjang_live"
    assert evidence["recommended_krw"] == 12_000
    assert evidence["market_recommended_krw"] == 12_000
    assert evidence["sample_count"] == 5
    assert evidence["sold_count"] == 2
    assert evidence["comparables"] == [
        {
            "platform": "bunjang",
            "status": "sold",
            "price_krw": 12_000,
            "title": "테스트브랜드 코트 참고 매물",
            "url": "https://m.bunjang.co.kr/products/12345",
            "updated_at_ts": 1_800_000_000.0,
        }
    ]
    assert evidence["visual_condition_grade"] == "A"
    assert evidence["condition_signals"] == ["소매 미세 사용감"]
    assert evidence["market_tier"] == "NON_MAINSTREAM"
    assert evidence["season_status"] == "SHOULDER"
    assert evidence["percentile_used"] == "P50"
    assert evidence["size_liquidity_factor"] == 1.0
    assert evidence["learned_multiplier"] == 1.0
    assert evidence["learned_sample_count"] == 0
    assert evidence["learned_avg_days_to_sell"] is None
    assert evidence["learned_basis"] == "none"
    assert len(evidence["pricing_steps"]) == 6
    assert evidence["pricing_steps"][0]["stage"] == "기준가"
    assert evidence["pricing_steps"][-1]["amount_krw"] == 12_000
    assert market.calls[0]["brand"] == "Test Brand"
    assert market.calls[0]["category"] == "코트"


def test_studio_price_evidence_displays_v2_pricing_reasoning(
    qapp: object, ledger_db: object
) -> None:
    sku_id = _create_photographed_sku(ledger_db, "PRICE-EVIDENCE-V2")
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku = repository.get_sku(sku_id)
    assert sku is not None
    repository.update_sku(
        sku_id,
        expected_lock_version=sku.lock_version,
        attributes={
            "ai_recommended_price_krw": 58_000,
            "bunjang_price_evidence": {
                "recommended_krw": 58_000,
                "sample_count": 5,
                "source": "bunjang_live",
                "market_tier": "HIGH_END",
                "visual_condition_grade": "A+",
                "percentile_used": "P75",
                "season_status": "PEAK",
                "retail_price_krw": 290_000,
                "defer_markdown_until_season": False,
                "learned_multiplier": 1.04,
                "learned_sample_count": 12,
                "learned_basis": "brand_category_tier",
                "query": "테스트 브랜드 코트",
                "min_krw": 35_000,
                "p25_krw": 45_000,
                "p50_krw": 52_000,
                "p75_krw": 65_000,
                "max_krw": 80_000,
                "sold_count": 3,
                "recent_sold_count": 2,
                "global_ai_estimated_price_krw": 70_000,
                "condition_grade": "사용감 적음",
                "condition_signals": ["소매 미세 사용감"],
                "platforms_used": ["bunjang", "karrot"],
                "pricing_steps": [
                    {
                        "stage": "기준가",
                        "basis": "국내 시세 P75 · 표본 5건",
                        "amount_krw": 65_000,
                    },
                    {
                        "stage": "하한선 · 반올림",
                        "basis": "15,000원 하한 · 1,000원 단위 반올림",
                        "amount_krw": 58_000,
                    },
                ],
                "comparables": [
                    {
                        "platform": "bunjang",
                        "status": "sold",
                        "price_krw": 58_000,
                        "title": "실제 참고 코트",
                        "url": "https://m.bunjang.co.kr/products/12345",
                        "updated_at_ts": 1_800_000_000.0,
                    }
                ],
            },
        },
    )
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]

    assert workspace.price_evidence_label.text() == (
        "추천가 58,000원 · 고가 · 상태 A+ (P75) · 제철 · 신품가 참고 290,000원"
        " · 자체학습 +4% (판매 12건)"
    )
    assert workspace.price_evidence_button.isEnabled()
    QTimer.singleShot(
        0,
        lambda: (
            workspace._price_evidence_dialog.accept()
            if workspace._price_evidence_dialog is not None
            else None
        ),
    )
    workspace.price_evidence_button.click()
    dialog = workspace._price_evidence_dialog
    assert dialog is not None
    assert dialog.windowTitle() == "가격 산정 근거 상세"
    assert "테스트 브랜드 코트" in dialog.summary_label.text()
    assert dialog.steps_table.rowCount() == 2
    assert dialog.steps_table.item(0, 0).text() == "기준가"
    assert dialog.steps_table.item(1, 2).text() == "58,000원"
    assert dialog.comparables_table.rowCount() == 1
    assert dialog.comparables_table.item(0, 3).text() == "실제 참고 코트"
    workspace.close()
    _ = qapp


@pytest.mark.skip(reason="판매 확정은 상품 통합 관리의 개별 팝업으로 이동됨")
def test_studio_manual_sale_outcome_confirms_sold_and_corrects_price(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    sku_id = _create_photographed_sku(ledger_db, "MANUAL-SALE")
    uow = LedgerUnitOfWork(ledger_db)  # type: ignore[arg-type]
    for state in (SkuState.ANALYZED, SkuState.LISTED):
        uow.transition_sku_state(
            sku_id,
            state,
            event_type=f"TEST_{state.value}",
            actor="studio_test",
        )
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db  # type: ignore[assignment]
    runtime.unit_of_work = uow
    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        record_sale_outcome_command=runtime.record_manual_sale_outcome,
    )
    workspace.state_filter.setCurrentIndex(workspace.state_filter.findData("ACTIVE"))
    workspace.inventory_list.setCurrentRow(_workspace_row_for_sku(workspace, sku_id))
    replies = iter(
        (
            ("DIRECT_CHAT", 27_000, "채팅 네고"),
            ("KARROT", 26_000, "사후 네고가 수정"),
        )
    )

    def accept_dialog(dialog: Any) -> int:
        channel, price, notes = next(replies)
        dialog.price_input.setValue(price)
        dialog.channel_input.setCurrentIndex(dialog.channel_input.findData(channel))
        dialog.notes_input.setText(notes)
        return QDialog.DialogCode.Accepted.value

    monkeypatch.setattr(
        studio_workspace_module._SaleOutcomeDialog, "exec", accept_dialog
    )  # type: ignore[attr-defined]
    messages: list[str] = []
    sale_popups: list[tuple[str, str]] = []
    monkeypatch.setattr(
        studio_workspace_module.QMessageBox,
        "information",
        lambda _parent, title, text: sale_popups.append((title, text)),
    )
    workspace.status_message.connect(messages.append)

    workspace.record_sale_outcome_button.click()

    outcomes = SaleOutcomeRepository(ledger_db).list_sale_outcomes()  # type: ignore[arg-type]
    sold = SkuRepository(ledger_db).get_sku(sku_id)  # type: ignore[arg-type]
    assert sold is not None
    assert sold.state == SkuState.SOLD
    assert sold.final_sold_price == 27_000
    assert all(
        workspace.inventory_list.item(row).data(256) != sku_id
        for row in range(workspace.inventory_list.count())
    )
    assert len(outcomes) == 1
    first = outcomes[0]
    assert first.source == "MANUAL_CONFIRM"
    assert first.channel_code == "DIRECT_CHAT"
    assert first.initial_list_price_krw == 25_000
    assert first.final_sold_price_krw == 27_000
    assert first.notes == "채팅 네고"
    assert sale_popups[-1][0] == "판매 확정 완료"
    assert "27,000원" in sale_popups[-1][1]
    assert "DIRECT_CHAT" in sale_popups[-1][1]
    first_outcome_id = first.outcome_id
    first_sold_at = first.sold_at
    assert "27,000원" in messages[-1]
    assert "DIRECT_CHAT" in messages[-1]

    workspace.record_sale_outcome_button.click()

    corrected_outcomes = SaleOutcomeRepository(ledger_db).list_sale_outcomes()  # type: ignore[arg-type]
    corrected = SkuRepository(ledger_db).get_sku(sku_id)  # type: ignore[arg-type]
    assert corrected is not None
    assert corrected.state == SkuState.SOLD
    assert corrected.final_sold_price == 26_000
    assert len(corrected_outcomes) == 1
    updated = corrected_outcomes[0]
    assert updated.outcome_id == first_outcome_id
    assert updated.channel_code == "KARROT"
    assert updated.initial_list_price_krw == 25_000
    assert updated.final_sold_price_krw == 26_000
    assert updated.notes == "사후 네고가 수정"
    assert updated.sold_at == first_sold_at
    assert "26,000원" in messages[-1]
    assert "KARROT" in messages[-1]
    assert sale_popups[-1][0] == "판매 확정 완료"
    assert "26,000원" in sale_popups[-1][1]
    workspace.close()
    _ = qapp


@pytest.mark.skip(reason="판매 확정은 상품 통합 관리의 개별 팝업으로 이동됨")
def test_studio_manual_sale_failure_shows_reason_in_warning_popup(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    sku_id = _create_photographed_sku(ledger_db, "MANUAL-SALE-FAILURE")

    def fail_sale(*_args: object) -> None:
        raise ValueError("폐기된 상품은 판매 확정할 수 없습니다.")

    workspace = StudioWorkspace(ledger_db, record_sale_outcome_command=fail_sale)  # type: ignore[arg-type]
    workspace.state_filter.setCurrentIndex(workspace.state_filter.findData("ACTIVE"))
    workspace.inventory_list.setCurrentRow(_workspace_row_for_sku(workspace, sku_id))
    monkeypatch.setattr(
        studio_workspace_module._SaleOutcomeDialog,
        "exec",
        lambda _dialog: QDialog.DialogCode.Accepted.value,
    )
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        studio_workspace_module.QMessageBox,
        "warning",
        lambda _parent, title, text: warnings.append((title, text)),
    )

    workspace.record_sale_outcome_button.click()

    assert warnings == [
        (
            "판매 확정 실패",
            "ValueError: 폐기된 상품은 판매 확정할 수 없습니다.",
        )
    ]
    workspace.close()
    _ = qapp



@pytest.mark.skip(reason="번개 운영 액션은 상품 통합 관리의 개별 팝업으로 이동됨")
def test_bunjang_selected_update_requires_confirmation_and_refreshes_badges(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    selected_id = _create_linked_bunjang_sku(
        ledger_db, "PUSH-SELECTED", dirty=True
    )
    other_id = _create_linked_bunjang_sku(ledger_db, "PUSH-OTHER", dirty=True)
    calls: list[list[str]] = []
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]

    def push(ids: list[str], **_kwargs: object) -> dict[str, object]:
        calls.append(list(ids))
        for sku_id in ids:
            sku = repository.get_sku(sku_id)
            assert sku is not None
            attributes = dict(sku.attributes)
            attributes["bunjang_sync_dirty"] = False
            repository.update_sku(
                sku_id,
                expected_lock_version=sku.lock_version,
                attributes=attributes,
            )
        return {
            "applied_count": len(ids),
            "failed_count": 0,
            "skipped_count": 0,
            "applied_sku_ids": ids,
            "failed": [],
            "skipped_sku_ids": [],
        }

    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        push_bunjang_updates_command=push,
    )
    workspace.state_filter.setCurrentIndex(workspace.state_filter.findData("ACTIVE"))
    workspace.inventory_list.setCurrentRow(_workspace_row_for_sku(workspace, selected_id))
    confirmation_texts: list[str] = []
    answers = iter((QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _parent, _title, text, *_args, **_kwargs: (
            confirmation_texts.append(text), next(answers)
        )[1],
    )
    completion_messages: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _parent, _title, text: completion_messages.append(text),
    )

    workspace.push_bunjang_selected_button.click()
    assert calls == []
    assert workspace._active_task is None
    workspace.push_bunjang_selected_button.click()
    _wait_for_background_task(workspace)

    assert calls == [[selected_id]]
    assert "선택한 1벌의 수정 내용(제목·가격·설명·태그·변경된 사진)" in confirmation_texts[0]
    assert "숨김 상태는 유지됩니다" in confirmation_texts[0]
    refreshed_sku = repository.get_sku(selected_id)
    assert refreshed_sku is not None
    assert refreshed_sku.attributes["bunjang_sync_dirty"] is False
    assert selected_id in [sku.sku_id for sku in workspace._skus]
    refreshed_card_sku = next(sku for sku in workspace._skus if sku.sku_id == selected_id)
    assert refreshed_card_sku.attributes["bunjang_sync_dirty"] is False
    assert workspace.inventory_cards[selected_id].state_label.text() == "●"
    assert workspace.inventory_cards[selected_id].state_label.toolTip() == "판매중"
    assert "동기화됨" in workspace.bunjang_sync_label.text()
    assert "PID remote-PUSH-SELECTED · Studio item BUNJANG-PUSH-SELECTED" in completion_messages[0]
    assert selected_id not in completion_messages[0]
    assert workspace.inventory_cards[other_id].state_label.text() == "●"
    assert workspace.inventory_cards[other_id].state_label.toolTip() == "수정 미반영 · 판매중"
    workspace.close()
    _ = qapp


@pytest.mark.skip(reason="번개 운영 액션은 상품 통합 관리의 개별 팝업으로 이동됨")
def test_bunjang_failure_popup_uses_pid_and_title_not_internal_sku_id(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    sku_id = _create_linked_bunjang_sku(ledger_db, "PUSH-FAIL")

    def fail_push(ids: list[str], **_kwargs: object) -> dict[str, object]:
        return {
            "applied_count": 0,
            "failed_count": 1,
            "skipped_count": 0,
            "failed": [{"sku_id": ids[0], "error": "원격 검증 실패"}],
        }

    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        push_bunjang_updates_command=fail_push,
    )
    workspace.state_filter.setCurrentIndex(workspace.state_filter.findData("ACTIVE"))
    workspace.inventory_list.setCurrentRow(_workspace_row_for_sku(workspace, sku_id))
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    completion_messages: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _parent, _title, text: completion_messages.append(text),
    )

    workspace.push_bunjang_selected_button.click()
    _wait_for_background_task(workspace)

    assert "PID remote-PUSH-FAIL · Studio item BUNJANG-PUSH-FAIL" in completion_messages[0]
    assert "원격 검증 실패" in completion_messages[0]
    assert sku_id not in completion_messages[0]
    workspace.close()
    _ = qapp


@pytest.mark.skip(reason="번개 운영 액션은 상품 통합 관리의 개별 팝업으로 이동됨")
def test_bunjang_unhide_and_remote_delete_require_approval(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    hidden_id = _create_linked_bunjang_sku(
        ledger_db, "UNHIDE", hidden=True
    )
    calls: list[tuple[str, list[str], bool | None]] = []

    def set_hidden(
        ids: list[str], *, hidden: bool, **_kwargs: object
    ) -> dict[str, object]:
        calls.append(("hidden", list(ids), hidden))
        return {
            "changed_count": len(ids),
            "failed_count": 0,
            "skipped_count": 0,
            "failed": [],
        }

    def delete_remote(ids: list[str], **_kwargs: object) -> dict[str, object]:
        calls.append(("delete", list(ids), None))
        return {
            "deleted_count": len(ids),
            "failed_count": 0,
            "skipped_count": 0,
            "failed": [],
        }

    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        set_bunjang_hidden_batch_command=set_hidden,
        delete_bunjang_remote_command=delete_remote,
    )
    workspace.state_filter.setCurrentIndex(workspace.state_filter.findData("ACTIVE"))
    workspace.inventory_list.setCurrentRow(_workspace_row_for_sku(workspace, hidden_id))
    question_args: list[tuple[object, ...]] = []
    answers = iter((QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes,
                    QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes))

    def ask(*args: object, **_kwargs: object) -> object:
        question_args.append(args)
        return next(answers)

    monkeypatch.setattr(QMessageBox, "question", ask)
    monkeypatch.setattr(QMessageBox, "information", lambda *_args: None)

    workspace.unhide_bunjang_button.click()
    assert calls == []
    workspace.unhide_bunjang_button.click()
    _wait_for_background_task(workspace)
    assert calls == [("hidden", [hidden_id], False)]

    workspace.delete_bunjang_remote_button.click()
    assert len(calls) == 1
    workspace.delete_bunjang_remote_button.click()
    _wait_for_background_task(workspace)
    assert calls == [
        ("hidden", [hidden_id], False),
        ("delete", [hidden_id], None),
    ]
    delete_confirmation = question_args[2]
    assert "영구 삭제하고 등록 연결을 해제합니다" in str(delete_confirmation[2])
    assert delete_confirmation[-1] == QMessageBox.StandardButton.No
    workspace.close()
    _ = qapp


@pytest.mark.skip(reason="번개 운영 액션은 상품 통합 관리의 개별 팝업으로 이동됨")
def test_bunjang_hide_controls_allow_remote_pid_when_local_hidden_flag_is_stale(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    hide_id = _create_linked_bunjang_sku(ledger_db, "STALE-HIDE", hidden=True)
    unhide_id = _create_linked_bunjang_sku(ledger_db, "STALE-UNHIDE", hidden=False)
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    for sku_id, stale_hidden in ((hide_id, False), (unhide_id, True)):
        sku = repository.get_sku(sku_id)
        assert sku is not None
        attributes = dict(sku.attributes)
        attributes["bunjang_hidden"] = stale_hidden
        repository.update_sku(
            sku_id,
            expected_lock_version=sku.lock_version,
            attributes=attributes,
        )
    hide_calls: list[list[str]] = []
    unhide_calls: list[tuple[list[str], bool]] = []

    def hide(ids: list[str]) -> dict[str, object]:
        hide_calls.append(list(ids))
        return {
            "hidden_count": len(ids),
            "failed_count": 0,
            "skipped_count": 0,
        }

    def set_hidden(
        ids: list[str], *, hidden: bool, **kwargs: object
    ) -> dict[str, object]:
        unhide_calls.append((list(ids), hidden))
        callback = kwargs.get("progress_callback")
        if callable(callback):
            for index, sku_id in enumerate(ids, start=1):
                callback(index, len(ids), sku_id)
        return {
            "changed_count": len(ids),
            "failed_count": 0,
            "skipped_count": 0,
        }

    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    monkeypatch.setattr(QMessageBox, "information", lambda *_args: None)
    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        hide_bunjang_command=hide,
        set_bunjang_hidden_batch_command=set_hidden,
    )
    workspace.state_filter.setCurrentIndex(workspace.state_filter.findData("ACTIVE"))

    workspace.inventory_list.setCurrentRow(_workspace_row_for_sku(workspace, hide_id))
    assert workspace.hide_bunjang_button.isEnabled()
    assert workspace.unhide_bunjang_button.isEnabled()
    workspace.hide_bunjang_button.click()
    _wait_for_background_task(workspace)
    assert hide_calls == [[hide_id]]

    workspace.inventory_list.clearSelection()
    workspace.inventory_list.setCurrentRow(_workspace_row_for_sku(workspace, unhide_id))
    assert workspace.unhide_bunjang_button.isEnabled()
    workspace.unhide_bunjang_button.click()
    _wait_for_background_task(workspace)
    assert unhide_calls == [([unhide_id], False)]
    workspace.close()
    _ = qapp
