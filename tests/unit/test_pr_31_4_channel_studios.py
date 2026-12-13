"""PR-31.4 tests for dedicated Bunjang and Band product studios."""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.domain.enums import GenderTarget
from nnos.hud.app import MissionControlWindow
from nnos.hud.theme import WARNING
from nnos.hud.views.band_studio_view import BAND_PRICE_PRESETS, BandStudioView
from nnos.hud.views.bunjang_studio_view import BUNJANG_TITLE_LIMIT, BunjangStudioView
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-31-4-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "pr-31-4.sqlite3")
    yield db
    db.close()


class _FakeRuntime:
    """Record publish commands without touching a real marketplace session."""

    def __init__(self) -> None:
        self.bunjang_calls: list[tuple[list[str], bool]] = []
        self.band_calls: list[tuple[list[str], int | None]] = []

    def publish_bunjang_batch(
        self,
        sku_ids,
        *,
        submit: bool = True,
        progress_callback=None,
    ) -> str:
        ids = [str(sku_id) for sku_id in sku_ids]
        self.bunjang_calls.append((ids, submit))
        if progress_callback is not None:
            progress_callback(1, len(ids), "번개 등록")
        return "번개 등록 완료"

    def enqueue_band_solo_reservations(
        self,
        sku_ids,
        *,
        band_price_override_krw: int | None = None,
        progress_callback=None,
    ) -> dict[str, object]:
        ids = [str(sku_id) for sku_id in sku_ids]
        self.band_calls.append((ids, band_price_override_krw))
        if progress_callback is not None:
            progress_callback(1, len(ids), "밴드 예약")
        return {
            "shell_band": {"queued_count": len(ids)},
            "skipped_count": 0,
            "failed_count": 0,
        }


def _create_sku(
    ledger_db: LedgerDatabase,
    suffix: str,
    *,
    title: str = "PR31.4 테스트 상품",
    base_price: int = 30_000,
    band_price: int = 12_000,
    attributes: dict[str, object] | None = None,
) -> str:
    uow = LedgerUnitOfWork(ledger_db)
    sku = uow.register_sku(
        sku_code=f"NN-PR314-{suffix}",
        content_uid=f"pr-31-4-content-{suffix}",
        title=title,
        brand="테스트브랜드",
        category="자켓",
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=base_price,
        band_list_price_krw=band_price,
    )
    if attributes:
        repository = SkuRepository(ledger_db)
        current = repository.get_sku(sku.sku_id)
        assert current is not None
        repository.update_sku(
            sku.sku_id,
            expected_lock_version=current.lock_version,
            attributes={**current.attributes, **attributes},
        )
    return sku.sku_id


def _wait_for_task(view: BunjangStudioView | BandStudioView) -> None:
    task = view._task
    if task is not None and task.isRunning():
        assert task.wait(5_000)
    QApplication.processEvents()


def test_bunjang_title_counter_warns_after_forty_characters(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    sku_id = _create_sku(ledger_db, "counter")
    view = BunjangStudioView(ledger_db)
    try:
        assert view.select_sku(sku_id)
        view.title_input.setText("가" * BUNJANG_TITLE_LIMIT)
        assert view.title_counter_label.text() == "40 / 40자"

        view.title_input.setText("가" * (BUNJANG_TITLE_LIMIT + 1))
        assert view.title_counter_label.text() == "41 / 40자"
        assert WARNING in view.title_counter_label.styleSheet()
    finally:
        _wait_for_task(view)
        view.close()
    _ = qapp


def test_bunjang_damine_copy_uses_plain_description(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    sku_id = _create_sku(ledger_db, "damine")
    standard = BunjangStudioView(ledger_db, store_profile_id="ninety_nine")
    damine = BunjangStudioView(ledger_db, store_profile_id="damine")
    try:
        assert standard.select_sku(sku_id)
        standard_bundle = standard._build_copy()
        assert standard_bundle is not None
        assert standard_bundle.plain_description is False

        assert damine.select_sku(sku_id)
        damine_bundle = damine._build_copy()
        assert damine_bundle is not None
        assert damine_bundle.plain_description is True
        assert "다미네" not in damine_bundle.body
    finally:
        standard.close()
        damine.close()
    _ = qapp


def test_bunjang_studio_register_buttons_call_runtime_publish(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    sku_id = _create_sku(ledger_db, "publish")
    runtime = _FakeRuntime()
    view = BunjangStudioView(ledger_db, runtime)
    try:
        assert view.select_sku(sku_id)
        assert view.bunjang_selected_button is view.publish_selected_button
        assert view.bunjang_all_button is view.publish_all_button
        assert view.save_button is view.save_bunjang_settings_button

        view.bunjang_selected_button.click()
        _wait_for_task(view)
        assert runtime.bunjang_calls == [([sku_id], True)]

        view.publish_all()
        _wait_for_task(view)
        assert runtime.bunjang_calls[-1] == ([sku_id], True)
    finally:
        _wait_for_task(view)
        view.close()
    _ = qapp


def test_band_studio_price_presets_and_copy_generation(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "band-copy",
        title="밴드 전용 반팔",
        band_price=12_000,
    )
    view = BandStudioView(ledger_db)
    try:
        assert view.select_sku(sku_id)
        assert list(view.band_price_preset_buttons) == [
            label for label, _amount in BAND_PRICE_PRESETS
        ]

        view.band_price_preset_buttons["1.5만"].click()
        assert view.band_price_input.value() == 15_000

        view.band_price_input.setValue(12_000)
        bundle = view._build_copy()
        assert bundle is not None
        assert bundle.channel == "BAND"
        assert bundle.price_krw == 12_000
        assert "12,000" in bundle.body
        assert "밴드 전용 반팔" in bundle.body
        assert "밴드 단독 직행" in view.band_only_checkbox.text()
    finally:
        _wait_for_task(view)
        view.close()
    _ = qapp


def test_band_studio_solo_publish_button_calls_reservation_runtime(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    sku_id = _create_sku(ledger_db, "band-solo", band_price=12_000)
    runtime = _FakeRuntime()
    view = BandStudioView(ledger_db, runtime)
    try:
        assert view.select_sku(sku_id)
        assert view.band_solo_publish_button is view.band_publish_button
        view.band_price_input.setValue(13_000)

        view.band_solo_publish_button.click()
        _wait_for_task(view)
        assert runtime.band_calls == [([sku_id], 13_000)]
    finally:
        _wait_for_task(view)
        view.close()
    _ = qapp


def test_main_window_routes_channel_studios_and_hides_core_publish_buttons(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    window = MissionControlWindow(ledger_db, store_profile_id="ninety_nine")
    try:
        assert window.nav_buttons[1].text() == "🎨 원장 작업실"
        assert [button.text() for button in window.nav_groups[3].sub_buttons] == [
            "번장 작업실",
            "상품 · 동기화",
            "가격 · 노출 최적화",
            "번장 급매 · 복구",
        ]
        assert [button.text() for button in window.nav_groups[4].sub_buttons] == [
            "밴드 작업실",
            "30일 게시 · 판매확정",
            "예약 · 로테이션",
        ]

        window.nav_groups[3].sub_buttons[0].click()
        assert window.stack.currentWidget() is window.bunjang_workspace
        assert window.bunjang_workspace.currentIndex() == 0
        assert window.bunjang_workspace.widget(0) is window.bunjang_studio

        window.nav_groups[4].sub_buttons[0].click()
        assert window.stack.currentWidget() is window.band_workspace
        assert window.band_workspace.currentIndex() == 0
        assert window.band_workspace.widget(0) is window.band_studio

        core = window.studio
        assert core.bunjang_selected_button.isHidden() is True
        assert core.bunjang_all_button.isHidden() is True
        assert core.band_solo_publish_button.isHidden() is True
        assert core.platform_copy_combo.isHidden() is True
        assert core.platform_copy_preview.isHidden() is True
        assert core.platform_copy_button.isHidden() is True
    finally:
        window.close()
    _ = qapp


def test_channel_studio_views_contain_no_raw_sql() -> None:
    views_dir = Path(__file__).resolve().parents[2] / "src" / "nnos" / "hud" / "views"
    source_files = tuple(views_dir.glob("*.py"))
    assert source_files
    for source_path in source_files:
        source = source_path.read_text(encoding="utf-8")
        assert "read_connection(" not in source, source_path.name
        assert "write_transaction(" not in source, source_path.name
        assert ".execute(" not in source, source_path.name
