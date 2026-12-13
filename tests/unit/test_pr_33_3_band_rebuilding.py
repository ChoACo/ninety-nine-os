"""Comprehensive tests for PR-33.3 (Track 3: Naver Band Precision Rebuilding)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.channels.band.shell_band.band_session import BandSession
from nnos.domain.band_validator import (
    can_safely_delete_band_post,
    validate_band_listing,
)
from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import ChannelCode, GenderTarget, SkuState
from nnos.hud.views.band_studio_view import BandStudioView
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_band_validator_and_fail_closed_deletion_guard() -> None:
    ok = validate_band_listing(
        title="[L] 나이키 윈드러너 자켓",
        body="상태 양호합니다. 사이즈 L.",
        price_krw=15_000,
        plain_description=True,
        photo_count=3,
    )
    assert ok.ok is True
    assert ok.errors == ()

    bad_damine = validate_band_listing(
        title="[L] 나인티나인 나이키 자켓",
        body="[ NINETY-NINE VINTAGE ] 안내문",
        price_krw=10_050,
        plain_description=True,
        photo_count=0,
    )
    assert bad_damine.ok is False
    assert any("100원" in e for e in bad_damine.errors)
    assert any("사진이 0장" in e for e in bad_damine.errors)
    assert any("다미네옷가게" in e for e in bad_damine.errors)

    # Strict fail-closed deletion guard
    assert can_safely_delete_band_post(comment_count=0, post_status="ACTIVE")[0] is True
    assert can_safely_delete_band_post(comment_count=None, post_status="ACTIVE")[0] is False
    assert can_safely_delete_band_post(comment_count=1, post_status="ACTIVE")[0] is False
    assert can_safely_delete_band_post(comment_count=0, post_status="SOLD")[0] is False


def test_band_session_detects_foreground_chrome_and_closes_before_headless_relaunch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = BandSession(root=tmp_path / "band_default")
    closed_calls: list[bool] = []
    launched_args: list[list[str]] = []

    states: list[dict[str, Any]] = [
        # Initial state: connected foreground Chrome, NO .nnos_chrome_mode marker
        {
            "connected": True,
            "target_ready": True,
            "headless": False,
            "endpoint": "http://127.0.0.1:9222",
            "profile": str(session.profile),
            "target_id": "t1",
        },
        # After close()
        {"connected": False, "target_ready": False, "profile": str(session.profile)},
        # After Popen headless launch
        {
            "connected": True,
            "target_ready": True,
            "headless": True,
            "endpoint": "http://127.0.0.1:9223",
            "profile": str(session.profile),
            "target_id": "t2",
        },
    ]

    def fake_status() -> dict[str, Any]:
        return states.pop(0) if len(states) > 1 else states[0]

    def fake_close() -> None:
        closed_calls.append(True)

    monkeypatch.setattr(session, "status", fake_status)
    monkeypatch.setattr(session, "close", fake_close)
    monkeypatch.setattr(BandSession, "chrome_path", staticmethod(lambda: Path("chrome.exe")))
    monkeypatch.setattr(
        "nnos.channels.band.shell_band.band_session.subprocess.Popen",
        lambda args, **_kw: launched_args.append(list(args)),
    )

    result = session.open(background=True)
    assert len(closed_calls) == 1
    assert len(launched_args) == 1
    assert "--headless=new" in launched_args[0]
    assert result["headless"] is True


def test_band_ledger_summarize_kpis_and_studio_crash_fix_with_live_validation(
    qapp: QApplication, tmp_path: Path
) -> None:
    assert qapp is not None
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    now_iso = kst_now_iso()

    skus = SkuRepository(db)
    sku = skus.create_sku(
        sku_code="BD01",
        content_uid="uid-bd-01",
        title="[L] 폴로 랄프로렌 셔츠",
        brand="폴로랄프로렌",
        category="셔츠",
        size="L",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=18_000,
        state=SkuState.READY,
    )

    band_repo = BandLedgerRepository(db)
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="7237_2001",
                post_uid="own:7237_2001",
                post_url="https://band.us/band/7237/post/2001",
                account_id="default",
                title="[L] 폴로 랄프로렌 셔츠",
                brand="폴로랄프로렌",
                category="셔츠",
                size="L",
                list_price_krw=10_000,
                sold_price_krw=10_000,
                post_status="SOLD",
                comment_count=2,
                posted_at=now_iso,
            ),
            BandLedgerPost(
                band_pid="7237_2002",
                post_uid="own:7237_2002",
                post_url="https://band.us/band/7237/post/2002",
                account_id="slot2",
                title="[M] 미분류 상의",
                brand="",
                category="기타",
                size="M",
                list_price_krw=5_000,
                post_status="ACTIVE",
                comment_count=1,
                posted_at=now_iso,
            ),
        ]
    )
    band_repo.upsert_cross_link(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND.value,
        remote_pid="7237_2001",
        remote_url="https://band.us/band/7237/post/2001",
        match_status="MANUAL",
        confidence=1.0,
    )

    summary = band_repo.summarize(days=30)
    assert summary["total"] == 2
    assert summary["active"] == 1
    assert summary["sold"] == 1
    assert summary["sold_revenue_krw"] == 10_000
    assert summary["linked"] == 1
    assert summary["band_only"] == 1
    assert summary["missing_photo_count"] == 2
    assert summary["missing_brand_count"] == 1
    assert summary["commented_active_count"] == 1

    # BandStudioView must NOT crash when selecting a SKU (load_sku_thumbnail fix)
    studio = BandStudioView(db, store_profile_id="damine")
    assert studio.select_sku_by_id(sku.sku_id) is True
    assert "✅" in studio.validation_badge.text()

    # Damine brand leak triggers live validation error
    studio.band_body_edit.setPlainText("[ NINETY-NINE VINTAGE ] 테스트")
    assert "규격 오류" in studio.validation_badge.text()
    studio.close()

    # InventoryMatrixView Band tab displays enriched KPIs
    inv_view = InventoryMatrixView(db)
    inv_view._apply_band_scan_result(
        {"rows": [
            {
                "post_uid": "p1",
                "post_url": "https://band.us/band/7237/post/2001",
                "account_id": "default",
                "title": "[L] 폴로 랄프로렌 셔츠",
                "brand": "폴로랄프로렌",
                "category": "셔츠",
                "size": "L",
                "list_price_krw": 10_000,
                "sold_price_krw": 10_000,
                "is_sold": True,
                "status_label": "판매확정",
                "sku_id": sku.sku_id,
                "posted_at": now_iso,
            }
        ]}
    )
    assert "1:1 연결 1건" in inv_view.band_summary_label.text()
    assert "₩10,000" in inv_view.band_summary_label.text()
    inv_view.close()
    db.close()
