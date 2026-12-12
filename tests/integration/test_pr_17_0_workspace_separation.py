from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

from conftest import create_sku
from PIL import Image
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QDialog, QInputDialog, QMessageBox, QPushButton

from nnos.bootstrap import NnosRuntime
from nnos.domain.enums import ChannelCode, ListingStatus, MediaRole, ShotType, SkuState
from nnos.hud.app import MissionControlWindow
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.hud.widgets.integrated_product_dialog import IntegratedProductDialog
from nnos.ledger.inventory_matrix_repo import PAGE_SIZE, InventoryMatrixRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def _wait_matrix(view: InventoryMatrixView) -> None:
    for _ in range(500):
        QTest.qWait(10)
        if not view.has_running_task():
            return
    raise AssertionError("Inventory matrix load timed out")


def _create_platform_sku(
    db: object,
    suffix: str,
    *,
    status: ListingStatus = ListingStatus.ACTIVE,
) -> str:
    sku_id = create_sku(db, suffix)  # type: ignore[arg-type]
    ListingRepository(db).create_listing(  # type: ignore[arg-type]
        sku_id=sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id=f"pid-{suffix}",
        listed_price_krw=30_000,
        listing_status=status,
    )
    return sku_id


def test_platform_matrix_database_pages_and_filter_resets_to_first_page(
    qapp: object, ledger_db: object
) -> None:
    for index in range(125):
        _create_platform_sku(ledger_db, f"PAGE-{index:03}")

    repo = InventoryMatrixRepository(ledger_db)  # type: ignore[arg-type]
    first, total = repo.list_page(page=1)
    second, _ = repo.list_page(page=2)
    third, _ = repo.list_page(page=3)
    assert (len(first), len(second), len(third), total) == (50, 50, 25, 125)

    view = InventoryMatrixView(ledger_db)  # type: ignore[arg-type]
    _wait_matrix(view)
    matrix_labels = {
        button.text() for button in view.findChildren(QPushButton)
    }
    assert {
        "🔄 번개 리스트 동기화",
        "📤 선택 번개 수정 반영",
        "👁 선택 숨김",
        "👁‍🗨 선택 숨김 해제",
        "💰 판매 확정",
        "📊 가격·노출 관리",
    } <= matrix_labels
    assert "🗑 선택 원격 삭제" not in matrix_labels
    assert not any("AI" in label or "캐시" in label for label in matrix_labels)
    assert view.model.rowCount() == PAGE_SIZE
    assert "1 / 3 페이지 (총 125벌 중 1~50)" == view.page_label.text()
    view.next_page_button.click()
    _wait_matrix(view)
    assert view._page == 2 and view.model.rowCount() == 50
    assert "2 / 3 페이지 (총 125벌 중 51~100)" == view.page_label.text()
    view.last_page_button.click()
    _wait_matrix(view)
    assert view._page == 3 and view.model.rowCount() == 25
    view._filter_widgets["operating_status"].setCurrentIndex(
        view._filter_widgets["operating_status"].findData("HIDDEN")
    )
    _wait_matrix(view)
    assert view._page == 1
    assert view.model.rowCount() == 0
    assert view.page_label.text() == "0 / 0 페이지 (총 0벌 중 0~0)"
    view.close()
    _ = qapp


def test_double_click_opens_integrated_dialog_without_switching_to_studio(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    sku_id = _create_platform_sku(ledger_db, "DOUBLE-CLICK")
    opened: list[str] = []
    monkeypatch.setattr(
        IntegratedProductDialog,
        "exec",
        lambda dialog: (opened.append(dialog._sku_id), 0)[1],
    )
    window = MissionControlWindow(ledger_db)  # type: ignore[arg-type]
    _wait_matrix(window.inventory_matrix)
    window.inventory_matrix.table.doubleClicked.emit(
        window.inventory_matrix.proxy.index(0, 3)
    )
    assert opened == [sku_id]
    assert window.stack.currentWidget() is window.inventory_matrix
    window.view_model.close()
    window._refresh_timer.stop()
    window._matrix_refresh_timer.stop()
    window._auto_sync_timer.stop()
    window.close()
    _ = qapp


def test_integrated_dialog_saves_and_connects_platform_operations(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    sku_id = _create_platform_sku(ledger_db, "DIALOG-ACTIONS")
    calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]

    def save(target_id: str, lock_version: int, fields: dict[str, object]) -> object:
        return repository.update_sku(
            target_id,
            expected_lock_version=lock_version,
            **fields,
        )

    def action(name: str):
        def invoke(*args: object, **kwargs: object) -> None:
            calls.append((name, args, kwargs))

        return invoke

    runtime = SimpleNamespace(
        save_studio_sku=save,
        push_bunjang_updates=action("push"),
        set_bunjang_hidden_batch=action("hidden"),
        record_manual_sale_outcome=action("sale"),
        delete_bunjang_remote_and_ledger=action("delete"),
    )
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    monkeypatch.setattr(QInputDialog, "getInt", lambda *_args, **_kwargs: (24_000, True))
    dialog = IntegratedProductDialog(ledger_db, sku_id, runtime)  # type: ignore[arg-type]
    dialog.title_input.setText("Updated registered item")
    dialog.save_button.click()
    saved = repository.get_sku(sku_id)
    assert saved is not None and saved.title == "Updated registered item"
    dialog.push_button.click()
    dialog.hide_button.click()
    dialog.unhide_button.click()
    dialog.sale_button.click()
    dialog.delete_button.click()
    assert [entry[0] for entry in calls] == ["push", "hidden", "hidden", "sale", "delete"]
    assert calls[1][2] == {"hidden": True}
    assert calls[2][2] == {"hidden": False}
    assert calls[3][1] == (sku_id, 24_000, "BUNJANG", "")
    assert all(button.text() for button in dialog.action_buttons)
    dialog.close()
    _ = qapp


def test_integrated_dialog_uses_effective_media_and_promotes_selected_image(
    qapp: object, ledger_db: object, tmp_path: Path
) -> None:
    sku_id = _create_platform_sku(ledger_db, "DIALOG-EFFECTIVE-MEDIA")
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    original_path = tmp_path / "original" / "front.jpg"
    shadow_path = tmp_path / "studio" / "front.png"
    detail_path = tmp_path / "original" / "detail.jpg"
    for path, color in (
        (original_path, "navy"),
        (shadow_path, "#987654"),
        (detail_path, "#456789"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (80, 100), color).save(path)

    front = repository.add_media(
        sku_id=sku_id,
        original_path=str(original_path),
        original_sha256=hashlib.sha256(original_path.read_bytes()).hexdigest(),
        shot_type=ShotType.FRONT,
        sort_order=0,
        is_primary=True,
    )
    repository.add_media(
        sku_id=sku_id,
        original_path=str(shadow_path),
        original_sha256=hashlib.sha256(shadow_path.read_bytes()).hexdigest(),
        media_role=MediaRole.STUDIO_SHADOW,
        shot_type=ShotType.FRONT,
        sort_order=0,
        studio_path=str(shadow_path),
    )
    detail = repository.add_media(
        sku_id=sku_id,
        original_path=str(detail_path),
        original_sha256=hashlib.sha256(detail_path.read_bytes()).hexdigest(),
        shot_type=ShotType.DETAIL,
        sort_order=1,
    )

    dialog = IntegratedProductDialog(ledger_db, sku_id)  # type: ignore[arg-type]
    assert dialog.thumbnail_strip.count() == 2
    shadow = next(
        item
        for item in repository.list_media(sku_id)
        if item.media_role == MediaRole.STUDIO_SHADOW
    )
    assert [media.media_id for media in dialog._media] == [
        shadow.media_id,
        detail.media_id,
    ]

    dialog.thumbnail_strip.setCurrentRow(1)
    dialog.set_primary_button.click()

    assert dialog.result() == QDialog.DialogCode.Rejected
    assert dialog.thumbnail_strip.item(0).data(Qt.ItemDataRole.UserRole) == detail.media_id
    assert dialog.thumbnail_strip.currentRow() == 0
    assert "수정 미반영" in dialog.status_badge.text()
    reordered = sorted(repository.list_media(sku_id), key=lambda item: item.sort_order)
    assert reordered[0].media_id == detail.media_id
    assert reordered[0].is_primary is True
    assert reordered[1].media_id == front.media_id
    updated = repository.get_sku(sku_id)
    assert updated is not None
    assert updated.attributes["bunjang_sync_dirty"] is True
    assert "images" in updated.attributes["bunjang_dirty_fields"]
    dialog.close()

    clean_attributes = dict(updated.attributes)
    clean_attributes["bunjang_sync_dirty"] = False
    clean_attributes["bunjang_dirty_fields"] = []
    repository.update_sku(
        sku_id,
        expected_lock_version=updated.lock_version,
        attributes=clean_attributes,
    )
    already_primary_dialog = IntegratedProductDialog(ledger_db, sku_id)  # type: ignore[arg-type]
    already_primary_dialog.set_primary_button.click()
    explicitly_marked = repository.get_sku(sku_id)
    assert explicitly_marked is not None
    assert explicitly_marked.attributes["bunjang_sync_dirty"] is True
    assert "images" in explicitly_marked.attributes["bunjang_dirty_fields"]
    already_primary_dialog.close()
    _ = qapp


def test_integrated_dialog_can_force_photos_and_reports_success(
    qapp: object,
    ledger_db: object,
    monkeypatch: object,
) -> None:
    sku_id = _create_platform_sku(ledger_db, "DIALOG-FORCE-PHOTOS")
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    observed_dirty: list[bool] = []

    def push(ids: list[str]) -> dict[str, object]:
        current = repository.get_sku(ids[0])
        observed_dirty.append(
            current is not None
            and current.attributes.get("bunjang_sync_dirty") is True
            and "images" in current.attributes.get("bunjang_dirty_fields", [])
        )
        return {"applied_count": 1, "failed_count": 0, "failed": []}

    messages: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _parent, _title, message: messages.append(message),
    )
    dialog = IntegratedProductDialog(
        ledger_db,
        sku_id,
        SimpleNamespace(push_bunjang_updates=push),
    )  # type: ignore[arg-type]

    assert not dialog.include_photos_checkbox.isChecked()
    dialog.include_photos_checkbox.setChecked(True)
    dialog.push_button.click()

    assert observed_dirty == [True]
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert messages and "성공 1건" in messages[0]
    dialog.close()
    _ = qapp


def test_integrated_dialog_shows_push_failure_reason_and_stays_open(
    qapp: object,
    ledger_db: object,
    monkeypatch: object,
) -> None:
    sku_id = _create_platform_sku(ledger_db, "DIALOG-PUSH-FAILURE")
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    observed_dirty: list[bool] = []

    def push(ids: list[str]) -> dict[str, object]:
        current = repository.get_sku(ids[0])
        observed_dirty.append(
            current is not None
            and "images" in current.attributes.get("bunjang_dirty_fields", [])
        )
        return {
            "applied_count": 0,
            "failed_count": 1,
            "failed": [{"sku_id": ids[0], "error": "원격 이미지 업로드가 거부되었습니다."}],
        }

    warnings: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _parent, _title, message: warnings.append(message),
    )
    dialog = IntegratedProductDialog(
        ledger_db,
        sku_id,
        SimpleNamespace(push_bunjang_updates=push),
    )  # type: ignore[arg-type]
    dialog.include_photos_checkbox.setChecked(True)
    dialog.push_button.click()

    assert observed_dirty == [True]
    assert dialog.result() == QDialog.DialogCode.Rejected
    assert warnings and "원격 이미지 업로드가 거부되었습니다." in warnings[0]
    dialog.close()
    _ = qapp


def test_integrated_dialog_sale_action_records_real_sale(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    sku_id = _create_platform_sku(ledger_db, "DIALOG-SALE")
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db  # type: ignore[assignment]
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)  # type: ignore[assignment]
    monkeypatch.setattr(QInputDialog, "getInt", lambda *_args, **_kwargs: (23_000, True))
    dialog = IntegratedProductDialog(ledger_db, sku_id, runtime)  # type: ignore[arg-type]

    dialog.sale_button.click()

    sold = SkuRepository(ledger_db).get_sku(sku_id)  # type: ignore[arg-type]
    outcomes = SaleOutcomeRepository(ledger_db).list_sale_outcomes()  # type: ignore[arg-type]
    assert sold is not None and sold.state == SkuState.SOLD
    assert sold.final_sold_price == 23_000
    assert len(outcomes) == 1 and outcomes[0].final_sold_price_krw == 23_000
    dialog.close()
    _ = qapp


def test_workspace_is_unlisted_only_and_registration_transfers_out(
    qapp: object, ledger_db: object
) -> None:
    waiting_id = LedgerUnitOfWork(ledger_db).register_sku(  # type: ignore[arg-type]
        sku_code="NN-PR17-WAITING",
        content_uid="pr17-waiting",
        title="Waiting product",
        base_list_price_krw=30_000,
    ).sku_id
    registered_id = _create_platform_sku(ledger_db, "WORKSPACE-REGISTERED")
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    assert workspace.state_filter.currentData() == "UNLISTED"
    shown = {
        workspace.inventory_list.item(row).data(Qt.ItemDataRole.UserRole)
        for row in range(workspace.inventory_list.count())
    }
    assert shown == {waiting_id}
    labels = {button.text() for button in workspace.findChildren(QPushButton)}
    assert not labels.intersection(
        {
            "🔄 선택 번개 수정 반영",
            "🙈 번개 상품숨김",
            "👁 번개 숨김 해제",
            "🗑 번개 원격 삭제",
            "💰 판매 확정 · 실거래가 기록",
        }
    )

    def publish(ids: list[str], **_kwargs: object) -> str:
        for target in ids:
            ListingRepository(ledger_db).create_listing(  # type: ignore[arg-type]
                sku_id=target,
                channel_code=ChannelCode.BUNJANG,
                remote_listing_id=f"pid-registered-{target[-6:]}",
                listed_price_krw=30_000,
                listing_status=ListingStatus.ACTIVE,
            )
        return "published"

    workspace._bunjang_batch_command = publish
    messages: list[str] = []
    workspace.status_message.connect(messages.append)
    workspace._start_bunjang_batch(publish, [waiting_id])
    for _ in range(500):
        QTest.qWait(10)
        if workspace._active_task is None:
            break
    assert workspace.inventory_list.count() == 0
    assert "1벌 번개 등록 완료 → [상품 통합 관리]로 이동됨" in messages
    matrix_rows, total = InventoryMatrixRepository(ledger_db).list_page()  # type: ignore[arg-type]
    assert total == 2
    assert {row.sku_id for row in matrix_rows} == {registered_id, waiting_id}
    workspace.close()
    _ = qapp


def test_dashboard_registered_top5_jumps_to_integrated_dialog(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    sku_id = _create_platform_sku(ledger_db, "DASH-JUMP")
    LedgerUnitOfWork(ledger_db).register_sku(  # type: ignore[arg-type]
        sku_code="NN-PR17-DASH-WORKSHOP",
        content_uid="pr17-dashboard-workshop",
        title="Unlisted dashboard item",
    )
    sku = SkuRepository(ledger_db).get_sku(sku_id)  # type: ignore[arg-type]
    assert sku is not None
    SkuRepository(ledger_db).update_sku(  # type: ignore[arg-type]
        sku_id,
        expected_lock_version=sku.lock_version,
        attributes={"bunjang_registered_at": "2026-11-01T00:00:00+09:00", "bunjang_views": 88},
    )
    opened: list[str] = []
    monkeypatch.setattr(
        IntegratedProductDialog,
        "exec",
        lambda dialog: (opened.append(dialog._sku_id), 0)[1],
    )
    window = MissionControlWindow(ledger_db)  # type: ignore[arg-type]
    snapshot = window.view_model.read_snapshot()
    assert snapshot.business.platform_count == 1
    assert snapshot.business.platform_dirty_count == 1
    assert snapshot.business.unlisted_count == 1
    assert snapshot.dirty_inventory[0].sku_id == sku_id
    window.dashboard.bind(snapshot)
    window.dashboard.kpi_values["workshop"].clicked.emit()  # type: ignore[attr-defined]
    assert window.stack.currentWidget() is window.studio
    window.dashboard.stale_buttons[0].click()
    window.dashboard.dirty_buttons[0].click()
    assert opened == [sku_id, sku_id]
    assert window.stack.currentWidget() is window.inventory_matrix
    window.view_model.close()
    window._refresh_timer.stop()
    window._matrix_refresh_timer.stop()
    window._auto_sync_timer.stop()
    window.close()
    _ = qapp
