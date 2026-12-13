"""Tests for PR-32.3 + PR-32.4: metadata repair, AI re-analysis, Band 1st-class ledger,
Chrome background consistency, and single unified inventory architecture."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PyQt6.QtWidgets import QApplication, QPushButton, QTableView

from nnos.bootstrap import build_runtime
from nnos.channels.band.shell_band.band_session import BandSession
from nnos.config import StorageConfig
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.domain.metadata_repair import infer_sku_metadata
from nnos.hud.app import MissionControlWindow
from nnos.hud.views.inventory_matrix_models import InventoryTableModel
from nnos.hud.widgets.integrated_product_dialog import IntegratedProductDialog
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import (
    InventoryMatrixFilters,
    InventoryMatrixRepository,
)
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.transports.web_cdp import WebCDPTransport


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_infer_sku_metadata_fixes_real_bunjang_recovery_cases() -> None:
    kids_padding = infer_sku_metadata(
        title="[당일발송] [150] TOP TEN KIDS 탑텐키즈 구스다운 패딩",
        current_brand="",
        current_category="기타",
        current_gender=GenderTarget.MEN,
        current_size="Free",
        price_krw=29_000,
    )
    assert kids_padding.gender_target == GenderTarget.KIDS
    assert kids_padding.category == "패딩/점퍼"
    assert kids_padding.size == "150"
    assert kids_padding.garment_season == "WINTER"
    assert kids_padding.brand != ""

    women_skirt = infer_sku_metadata(
        title="[당일발송] [55] SHE'S MISS 쉬즈미스 플리츠 스커트",
        current_brand="원사이즈",
        current_category="기타",
        current_gender=GenderTarget.MEN,
        current_size="Free",
        price_krw=18_000,
    )
    assert women_skirt.gender_target == GenderTarget.WOMEN
    assert women_skirt.category == "스커트"
    assert women_skirt.size == "55"
    assert women_skirt.brand != "원사이즈"

    bogus_bracket = infer_sku_metadata(
        title="[당일발송] [F1] ab.f.z F1 사이즈 배색 롱 원피스",
        current_brand="F1",
        current_category="기타",
        current_gender=GenderTarget.MEN,
        current_size="Free",
        price_krw=22_000,
    )
    assert bogus_bracket.brand != "F1"
    assert bogus_bracket.category == "원피스"
    assert bogus_bracket.gender_target == GenderTarget.WOMEN


def test_repair_inventory_metadata_respects_manual_locks(tmp_path: Path) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "store")
    runtime = build_runtime(storage)
    repo = SkuRepository(runtime.db)
    sku1 = repo.create_sku(
        sku_code="449936644",
        content_uid="uid-repair-1",
        state=SkuState.LISTED,
        title="[당일발송] [150] TOP TEN KIDS 탑텐키즈 바람막이 자켓",
        brand="",
        category="기타",
        gender_target=GenderTarget.MEN,
        size="Free",
        base_list_price_krw=15_000,
    )
    sku2 = repo.create_sku(
        sku_code="449941519",
        content_uid="uid-repair-2",
        state=SkuState.LISTED,
        title="[당일발송] [55] 쉬즈미스 원피스",
        brand="사용자수동브랜드",
        category="기타",
        gender_target=GenderTarget.MEN,
        size="55",
        base_list_price_krw=18_000,
        attributes={"manual_locked_fields": ["brand"]},
    )

    result = runtime.repair_inventory_metadata()
    assert result["scanned"] == 2
    assert result["updated"] == 2

    updated1 = repo.get_sku(sku1.sku_id)
    updated2 = repo.get_sku(sku2.sku_id)
    assert updated1 is not None
    assert updated2 is not None
    assert updated1.gender_target == GenderTarget.KIDS
    assert updated1.category == "자켓"
    assert updated1.size == "150"
    assert updated2.brand == "사용자수동브랜드"
    assert updated2.category == "원피스"
    assert updated2.gender_target == GenderTarget.WOMEN


def test_integrated_product_dialog_removes_remote_delete_and_adds_ai_reanalyze(
    qapp: QApplication, tmp_path: Path
) -> None:
    db = LedgerDatabase(tmp_path / "dialog.sqlite3")
    repo = SkuRepository(db)
    sku = repo.create_sku(
        sku_code="445874898",
        content_uid="uid-dialog-1",
        state=SkuState.LISTED,
        title="[당일발송] 상의",
        brand="어반스터프",
        category="기타",
        gender_target=GenderTarget.MEN,
        size="Free",
        base_list_price_krw=12_000,
    )
    ListingRepository(db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="445874898",
        listed_price_krw=12_000,
        listing_status=ListingStatus.ACTIVE,
    )

    called: list[tuple[tuple[str, ...], bool]] = []

    def fake_analyze(sku_ids: tuple[str, ...], *, force_refresh: bool = False) -> tuple[str, ...]:
        called.append((sku_ids, force_refresh))
        current = repo.get_sku(sku.sku_id)
        assert current is not None
        repo.update_sku(
            sku.sku_id,
            expected_lock_version=current.lock_version,
            category="셔츠/블라우스",
            gender_target=GenderTarget.UNISEX,
        )
        return sku_ids

    runtime = SimpleNamespace(analyze_studio_skus=fake_analyze)
    dialog = IntegratedProductDialog(db, sku.sku_id, runtime=runtime)
    try:
        assert not hasattr(dialog, "delete_button")
        button_texts = [b.text() for b in dialog.findChildren(QPushButton)]
        assert not any("원격 삭제" in text for text in button_texts)
        assert any("AI 재분석" in text for text in button_texts)
        assert dialog.reanalyze_button.isEnabled()

        fake_analyze((sku.sku_id,), force_refresh=True)
        dialog._reload_form_from_sku()
        assert dialog.category_input.text() == "셔츠/블라우스"
        assert dialog.gender_input.currentData() == "UNISEX"
        assert called == [((sku.sku_id,), True)]
    finally:
        dialog.close()


def test_band_30d_ledger_import_creates_first_class_links_and_unified_filter(
    tmp_path: Path,
) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "store")
    runtime = build_runtime(storage)
    sku_repo = SkuRepository(runtime.db)
    listing_repo = ListingRepository(runtime.db)

    sku_both = sku_repo.create_sku(
        sku_code="1001",
        content_uid="uid-both",
        state=SkuState.LISTED,
        title="폴로 랄프로렌 옥스포드 셔츠",
        brand="폴로 랄프로렌",
        category="셔츠",
        size="L",
        base_list_price_krw=29_000,
    )
    listing_repo.create_listing(
        sku_id=sku_both.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="1001",
        listed_price_krw=29_000,
        listing_status=ListingStatus.ACTIVE,
    )

    sku_band_only = sku_repo.create_sku(
        sku_code="1002",
        content_uid="uid-band-only",
        state=SkuState.LISTED,
        title="아디다스 트랙탑 자켓",
        brand="아디다스",
        category="자켓",
        size="100",
        base_list_price_krw=24_000,
    )
    sku_unlinked = sku_repo.create_sku(
        sku_code="1003",
        content_uid="uid-unlinked",
        state=SkuState.READY,
        title="미등록 스튜디오 상품",
        brand="나이키",
        category="티셔츠",
        size="M",
        base_list_price_krw=19_000,
    )

    # Stub scan_band_own_posts_with_matches to test 1st-class ledger linking cleanly
    runtime.scan_band_own_posts_with_matches = MagicMock(
        return_value={
            "rows": [
                {
                    "account_id": "default",
                    "status_label": "진행중",
                    "sold_price_krw": None,
                    "list_price_krw": 29_000,
                    "posted_at": "2026-12-10T10:00:00+09:00",
                    "title": "폴로 랄프로렌 옥스포드 셔츠",
                    "comment_count": 0,
                    "post_url": "https://www.band.us/band/72376285/post/9001",
                    "matched_sku_id": sku_both.sku_id,
                },
                {
                    "account_id": "slot2",
                    "status_label": "낙찰 확정",
                    "sold_price_krw": 24_000,
                    "list_price_krw": 24_000,
                    "posted_at": "2026-12-11T10:00:00+09:00",
                    "title": "아디다스 트랙탑 자켓",
                    "comment_count": 2,
                    "post_url": "https://www.band.us/band/72376285/post/9002",
                    "matched_sku_id": sku_band_only.sku_id,
                },
            ],
            "total": 2,
            "confirmed": 1,
            "candidates": 0,
        }
    )

    result = runtime.import_band_30d_ledger(days=30)
    assert result["total_posts"] == 2
    assert result["matched_skus"] == 2
    assert result["linked_listings"] == 2

    # Idempotent second run creates 0 duplicate listings
    second = runtime.import_band_30d_ledger(days=30)
    assert second["linked_listings"] == 0

    matrix_repo = InventoryMatrixRepository(runtime.db)
    all_rows, _ = matrix_repo.list_page(InventoryMatrixFilters(channel="ALL"))
    bj_rows, _ = matrix_repo.list_page(InventoryMatrixFilters(channel="BUNJANG"))
    band_rows, _ = matrix_repo.list_page(InventoryMatrixFilters(channel="BAND"))
    unlinked_rows, _ = matrix_repo.list_page(InventoryMatrixFilters(channel="UNLINKED"))

    assert {r.sku_id for r in all_rows} == {sku_both.sku_id, sku_band_only.sku_id}
    assert {r.sku_id for r in bj_rows} == {sku_both.sku_id}
    assert {r.sku_id for r in band_rows} == {sku_both.sku_id, sku_band_only.sku_id}
    assert {r.sku_id for r in unlinked_rows} == {sku_unlinked.sku_id}

    both_row = next(r for r in all_rows if r.sku_id == sku_both.sku_id)
    band_only_row = next(r for r in all_rows if r.sku_id == sku_band_only.sku_id)
    assert InventoryTableModel._channel_badge_text(both_row) == "⚡번장 · 🟢밴드"
    assert InventoryTableModel._channel_badge_text(band_only_row) == "🟢밴드"
    assert InventoryTableModel._channel_badge_text(unlinked_rows[0]) == "미등록"


def test_chrome_mode_marker_persists_across_band_and_cdp_instances(tmp_path: Path) -> None:
    # 1. BandSession persists .nnos_chrome_mode across fresh instances
    band_root = tmp_path / "band_profile"
    s1 = BandSession(root=band_root)
    s1._write_persisted_mode(True)
    s2 = BandSession(root=band_root)
    assert s2._read_persisted_mode() is True
    assert s2._last_background is True
    s2._clear_persisted_mode()
    assert s2._read_persisted_mode() is None

    # 2. WebCDPTransport reads persisted foreground mode and relaunches when background=True
    cdp_root = tmp_path / "bunjang_profiles"
    launcher = MagicMock()
    launcher.resolve_chrome_path.return_value = Path("/usr/bin/google-chrome")
    launcher.spawn.return_value = 9999
    transport = WebCDPTransport(
        channel_name="bunjang",
        account_id="default",
        profile_root=cdp_root,
        target_url="https://proshop.bunjang.co.kr/",
        background=True,
        launcher=launcher,
        open_poll_attempts=2,
        open_poll_interval_sec=0.0,
    )
    cdp_profile = transport._profile_dir
    cdp_profile.mkdir(parents=True, exist_ok=True)
    (cdp_profile / ".nnos_chrome_mode").write_text("foreground", encoding="utf-8")
    verified = SimpleNamespace(
        port=9222,
        endpoint="http://127.0.0.1:9222",
        ws_debugger_url="ws://127.0.0.1:9222/devtools/browser/abc",
        ws_path="/devtools/browser/abc",
        browser_version="Chrome/130",
    )
    probe_calls = {"count": 0}

    def fake_probe():
        probe_calls["count"] += 1
        return verified if probe_calls["count"] in {1, 3} else None

    transport._probe_verified_endpoint = fake_probe  # type: ignore[method-assign]
    transport.close = MagicMock()  # type: ignore[method-assign]
    transport.ensure_single_tab = MagicMock()  # type: ignore[method-assign]
    transport.check_transport = MagicMock(return_value=MagicMock())  # type: ignore[method-assign]

    transport.open(background=True)
    transport.close.assert_called_once()
    launcher.spawn.assert_called_once()
    assert (cdp_profile / ".nnos_chrome_mode").read_text(encoding="utf-8") == "background"


def test_unified_inventory_ui_and_bunjang_hub_jump_button(
    qapp: QApplication, tmp_path: Path
) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "store")
    runtime = build_runtime(storage)
    window = MissionControlWindow(
        runtime.db, runtime=runtime, storage=storage, store_profile_id="ninety_nine"
    )
    try:
        # 1. SettingsView has Band 30d 1st-class ledger import button
        assert "네이버밴드 30일 원장 불러오기" in window.settings.band_ledger_import_button.text()

        # 2. 통합 관리 > 전체 재고 has channel chips + metadata repair + AI reanalyze
        all_tab = window.inventory_matrix.session_tabs.widget(0)
        all_buttons = {b.text() for b in all_tab.findChildren(QPushButton)}
        assert {"전체 채널", "⚡ 번개장터", "🟢 네이버밴드", "미등록"}.issubset(all_buttons)
        assert "🧹 메타 일괄 보정" in all_buttons
        assert "✨ 선택 AI 재분석" in all_buttons

        # 3. 번개장터 > 상품 · 동기화 has NO duplicated QTableView, has 1-click jump button
        bj_tab = window.inventory_matrix.bunjang_session_tab
        assert bj_tab is not None
        assert bj_tab.findChildren(QTableView) == []
        window.inventory_matrix.open_bunjang_unified_button.click()
        assert window.stack.currentWidget() is window.inventory_matrix
        assert window.inventory_matrix._channel_filter == "BUNJANG"
    finally:
        window.close()
