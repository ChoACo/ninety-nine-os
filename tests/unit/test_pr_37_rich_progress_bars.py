"""PR-37: High-visibility determinate progress bars with percentages and task details."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtWidgets import QApplication, QLabel, QProgressBar

from nnos.hud.theme import DARK_MONOCHROME_QSS
from nnos.hud.views.band_studio_view import BandStudioView
from nnos.hud.views.bunjang_studio_view import BunjangStudioView
from nnos.hud.views.cashflow_liquidation_view import CashflowLiquidationView
from nnos.hud.views.channel_studio_shared import progress_callback
from nnos.hud.views.dashboard_view import DashboardView
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.hud.views.optimization_center import OptimizationCenter, _invoke_with_progress
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.hud.widgets.design_system import (
    PROGRESS_BAR_HEIGHT,
    apply_progress_state,
    format_progress_text,
    style_progress_bar,
)
from nnos.ledger.connection import LedgerDatabase

_APP: QApplication | None = None


def _app() -> QApplication:
    global _APP
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    _APP = QApplication([])
    return _APP


def _db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "nnos.sqlite3")
    db.migrate()
    return db


def test_format_progress_text_determinate_and_indeterminate() -> None:
    assert format_progress_text(3, 10, "번개 수정 반영") == "번개 수정 반영 · 3/10 (30%)"
    assert format_progress_text(0, 29, "준비 중") == "준비 중 · 0/29 (0%)"
    assert format_progress_text(15, 10, "완료") == "완료 · 10/10 (100%)"
    assert format_progress_text(0, 0, "번개 동기화") == "번개 동기화 · 진행 중…"
    assert format_progress_text(12, 0, "번개 수집") == "번개 수집 · 12건 진행 중…"
    assert (
        format_progress_text(5, 20, "10건 수집", indeterminate=True)
        == "10건 수집 · (5/20) 진행 중…"
    )


def test_apply_progress_state_and_theme_qss() -> None:
    _app()
    qss = DARK_MONOCHROME_QSS
    assert "min-height: 20px;" in qss
    assert "font-weight: 600;" in qss

    bar = style_progress_bar(QProgressBar())
    label = QLabel("")
    assert bar.isTextVisible() is True
    assert bar.height() == PROGRESS_BAR_HEIGHT

    text = apply_progress_state(bar, 7, 28, "AI 분석 · 자켓", status_label=label)
    assert text == "AI 분석 · 자켓 · 7/28 (25%)"
    assert bar.minimum() == 0
    assert bar.maximum() == 28
    assert bar.value() == 7
    assert bar.format() == text
    assert label.text() == text

    ind_text = apply_progress_state(bar, 0, 0, "세션 연결", status_label=label)
    assert ind_text == "세션 연결 · 진행 중…"
    assert bar.minimum() == 0
    assert bar.maximum() == 0
    assert label.text() == ind_text


def test_inventory_matrix_view_shows_label_and_percentage(tmp_path: Path) -> None:
    _app()
    db = _db(tmp_path)
    try:
        view = InventoryMatrixView(db, defer_initial_load=True)
        assert view.progress.isTextVisible() is True
        assert view.progress.height() == PROGRESS_BAR_HEIGHT

        view._set_progress_active(True, "번개장터 수정 반영 중…")
        assert view.progress_container.isVisibleTo(view) is True
        assert "번개장터 수정 반영 중…" in view.progress_label.text()

        view._show_progress(4, 10, "번개 수정 반영 · 폴로 니트")
        assert view.progress.minimum() == 0
        assert view.progress.maximum() == 10
        assert view.progress.value() == 4
        assert "4/10 (40%)" in view.progress.format()
        assert "4/10 (40%)" in view.progress_label.text()
        assert "폴로 니트" in view.progress_label.text()

        view._set_progress_active(False)
        assert view.progress_container.isVisibleTo(view) is False
        assert view.progress_label.text() == ""
    finally:
        db.close()


def test_channel_studios_have_determinate_progress_bars(tmp_path: Path) -> None:
    _app()
    db = _db(tmp_path)
    try:
        bunjang = BunjangStudioView(db, defer_initial_load=True)
        band = BandStudioView(db, defer_initial_load=True)

        for view in (bunjang, band):
            assert view.progress_bar.isTextVisible() is True
            assert view.progress_bar.height() == PROGRESS_BAR_HEIGHT
            view._on_task_progress_detail(3, 12, "일괄 등록 · 테스트 상품")
            assert view.progress_bar.maximum() == 12
            assert view.progress_bar.value() == 3
            assert "3/12 (25%)" in view.progress_bar.format()
            assert "3/12 (25%)" in view.progress_label.text()

        captured: list[tuple[int, int, str]] = []
        cb = progress_callback(lambda cur, tot, msg: captured.append((cur, tot, msg)))
        cb(2, 5, "업로드 중")
        assert captured == [(2, 5, "업로드 중")]
    finally:
        db.close()


def test_studio_cashflow_optimization_and_dashboard_progress_bars(
    tmp_path: Path,
) -> None:
    _app()
    db = _db(tmp_path)
    try:
        studio = StudioWorkspace(db, defer_initial_load=True)
        assert studio.progress_bar.isTextVisible() is True
        studio._update_task_progress(2, 8, "누끼 생성 · NN-001")
        assert studio.progress_bar.maximum() == 8
        assert studio.progress_bar.value() == 2
        assert "2/8 (25%)" in studio.progress_bar.format()
        assert "2/8 (25%)" in studio.progress_label.text()

        cashflow = CashflowLiquidationView(db)
        assert cashflow.progress.isTextVisible() is True
        assert cashflow.band_progress.isTextVisible() is True
        cashflow._on_task_progress(5, 10, "급매 반영")
        assert cashflow.progress.maximum() == 10
        assert cashflow.progress.value() == 5
        assert "5/10 (50%)" in cashflow.progress.format()
        assert "5/10 (50%)" in cashflow.action_label.text()

        opt = OptimizationCenter(db, defer_initial_load=True)
        assert opt.progress_bar.isTextVisible() is True
        assert opt.band_progress_bar.isTextVisible() is True
        opt._update_progress(3, 6, "상품 진단 · 폴로 셔츠")
        assert opt.progress_bar.value() == 3
        assert "3/6 (50%)" in opt.progress_bar.format()
        assert "폴로 셔츠" in opt.progress_label.text()

        # Verify _invoke_with_progress preserves detail instead of discarding it
        reported: list[tuple[int, int, str]] = []

        def fake_cmd(*, progress_callback=None):
            if progress_callback is not None:
                progress_callback(1, 4, "NN-0099 자켓")
            return []

        _invoke_with_progress(
            fake_cmd,
            lambda cur, tot, msg: reported.append((cur, tot, msg)),
            progress_label="상품 진단 중",
        )
        assert reported == [(1, 4, "상품 진단 중 · NN-0099 자켓")]

        dash = DashboardView()
        dash.show_command_progress(4, 5, "번개 동기화")
        assert "4/5 (80%)" in dash.command_progress.format()
        dash.show_market_harvest_progress(2, 10, "시세 보강")
        assert "2/10 (20%)" in dash.market_harvest_progress.format()
    finally:
        db.close()
