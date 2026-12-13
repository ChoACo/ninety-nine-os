"""Unit tests for PR-41: unified one-stop Platform Studio (플랫폼 작업실)."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtWidgets import QApplication

from nnos.domain.enums import SkuState
from nnos.hud.app import MissionControlWindow
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository

_APP: QApplication | None = None


def _app() -> QApplication:
    global _APP
    inst = QApplication.instance()
    if isinstance(inst, QApplication):
        _APP = inst
        return inst
    _APP = QApplication([])
    return _APP


def test_unified_platform_studio_exposes_direct_bunjang_and_band_publish_controls(
    tmp_path: Path,
) -> None:
    _app()
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()

    called_instant: list[list[str]] = []

    def _fake_instant(sku_ids: list[str], *, submit: bool = True, progress_callback=None) -> str:
        called_instant.append(list(sku_ids))
        if progress_callback is not None:
            progress_callback(1, 1, "즉시 올리기 완료")
        return f"번개장터 즉시 올리기 완료 · 성공 {len(sku_ids)}벌 · 실패/미준비 0벌"

    with db.write_transaction():
        sku = SkuRepository(db).create_sku(
            sku_code="NN-UNI-01",
            content_uid="uid-uni-01",
            title="[M] Stussy 스투시 후드티",
            brand="Stussy",
            category="후드티",
            base_list_price_krw=45000,
            state=SkuState.ANALYZED,
        )

    studio = StudioWorkspace(
        db,
        bunjang_instant_command=_fake_instant,
        defer_initial_load=False,
    )

    assert not studio.bunjang_instant_button.isHidden()
    assert not studio.bunjang_selected_button.isHidden()
    assert not studio.bunjang_all_button.isHidden()
    assert not studio.band_solo_publish_button.isHidden()
    assert "즉시 올리기" in studio.bunjang_instant_button.text()
    assert "일괄등록" in studio.bunjang_selected_button.text()
    assert "밴드" in studio.band_solo_publish_button.text()

    studio.select_sku(sku.sku_id)
    assert studio._selected_sku_ids() == [sku.sku_id]  # noqa: SLF001


def test_mission_control_sidebar_uses_platform_studio_and_queue_tab(tmp_path: Path) -> None:
    _app()
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    window = MissionControlWindow(db, prewarm_cdp=False)
    try:
        nav_texts = [btn.text() for btn in window.nav_buttons]
        assert any("플랫폼 작업실" in text for text in nav_texts)
        bunjang_group = next(g for g in window.nav_groups if "번개장터" in g.header_button.text())
        sub_labels = [btn.text() for btn in bunjang_group.sub_buttons]
        assert "⏳ 등록 대기열" in sub_labels
        assert window.bunjang_workspace.count() == 5
    finally:
        window.close()
