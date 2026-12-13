from __future__ import annotations

from PyQt6.QtTest import QTest

from nnos.hud.app import MissionControlWindow
from nnos.hud.theme import StatusBadge, status_label
from nnos.hud.views.inventory_matrix_view import InventoryTableModel
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRow


def test_workflow_sidebar_order_and_navigation(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    window = MissionControlWindow(ledger_db)  # type: ignore[arg-type]
    monkeypatch.setattr(window.inventory_matrix, "reload", lambda *_args: None)  # type: ignore[attr-defined]
    monkeypatch.setattr(window.optimization, "refresh", lambda *_args: None)  # type: ignore[attr-defined]
    try:
        assert [button.text() for button in window.nav_buttons] == [
            "📊 관제 대시보드 ▾",
            "🎨 원장 작업실",
            "📦 통합 관리 ▸",
            "⚡ 번개장터 ▸",
            "🟢 네이버밴드 ▸",
            "⚙ 설정 · 로그인",
        ]
        expected = (
            window.dashboard_hub,
            window.studio,
            window.inventory_matrix,
            window.bunjang_workspace,
            window.band_workspace,
            window.settings,
        )
        for button, view in zip(window.nav_buttons, expected, strict=True):
            button.click()
            assert window.stack.currentWidget() is view
    finally:
        window.close()
    _ = qapp


def test_mini_hud_toggles_updates_and_closes_with_main_window(
    qapp: object, ledger_db: object
) -> None:
    window = MissionControlWindow(ledger_db)  # type: ignore[arg-type]
    overlay = window.mini_hud
    try:
        assert not overlay.isVisible()
        window.mini_hud_toggle.click()
        assert overlay.isVisible()
        overlay.update_state(
            gpu_util_pct=14,
            progress_label="AI 분석",
            task_detail="현재 처리 중 상품 · AI 분석 단계",
            progress_value=103,
            progress_total=295,
            game_yielding=True,
        )
        assert overlay.gpu_label.text() == "GPU 14% · 🎮 양보중"
        assert overlay.task_label.text() == "AI 분석 103/295 · 34%"
        assert overlay.detail_label.text() == "현재 처리 중 상품 · AI 분석 단계"
        overlay.expand_button.click()
        assert overlay.size().width() == 360
        assert overlay.size().height() == 150
        overlay.expand_button.click()
        assert overlay.size().height() == 46
        assert window.close()
        QTest.qWait(10)
        assert not overlay.isVisible()
    finally:
        if window.isVisible():
            window.close()
    _ = qapp


def test_shared_status_labels_render_korean_in_table_and_checkpoint_badge(
    qapp: object,
) -> None:
    row = InventoryMatrixRow(
        sku_id="status-sku",
        pid="pid-1",
        title="상품",
        brand="브랜드",
        category="의류",
        gender_target="UNISEX",
        size="M",
        market_tier="MAINSTREAM",
        visual_grade="A",
        sku_state="LISTED",
        season_status="OFF_SEASON",
        price_krw=300_000,
        ai_price_krw=200_000,
        listing_status="ACTIVE",
        hidden=False,
        sync_status="DIRTY",
        registered_at=None,
        age_days=12,
        views=10,
        likes=1,
        thumbnail_path=None,
        tags=(),
        lock_version=0,
    )
    model = InventoryTableModel()
    model.set_rows([row])
    assert model.data(model.index(0, 6)) == "공용 / M"
    assert model.data(model.index(0, 7)).startswith("주류")
    assert model.data(model.index(0, 8)) == "판매중"
    assert model.data(model.index(0, 9)) == "역시즌"
    assert model.data(model.index(0, 11)).endswith("▼ -33%")
    assert model.data(model.index(0, 13)) == "수정 미반영"
    badge = StatusBadge("SUCCEEDED")
    assert badge.text() == "완료"
    assert status_label("MAINSTREAM") == "주류"
    model.close()
    _ = qapp


def test_exception_queue_uses_centered_empty_state(qapp: object) -> None:
    from nnos.hud.views.exception_queue import ExceptionQueueView

    view = ExceptionQueueView()
    view.bind(())
    view.show()
    qapp.processEvents()  # type: ignore[attr-defined]
    assert view.empty_state.isVisible()
    assert "현재 처리할 예외 항목이 없습니다" in view.empty_state.text()
    assert not view.list_panel.isVisible()
    assert not view.detail_panel.isVisible()
    view.close()
    _ = qapp
