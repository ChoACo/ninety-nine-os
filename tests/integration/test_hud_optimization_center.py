from __future__ import annotations

from PyQt6.QtCore import QTimer
from PyQt6.QtTest import QTest

from nnos.bootstrap import NnosRuntime
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hud.app import MissionControlWindow
from nnos.hud.views.optimization_center import OptimizationCenter
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.optimization_repo import OptimizationProposalRepository
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def test_mission_control_inserts_inventory_matrix_before_studio_and_optimization(
    qapp: object, ledger_db: object
) -> None:
    window = MissionControlWindow(ledger_db)  # type: ignore[arg-type]

    assert window.nav_buttons[0].text() == "관제 대시보드"
    assert window.nav_buttons[1].text() == "상품 통합 관리"
    assert window.nav_buttons[2].text() == "상품 작업실"
    assert window.nav_buttons[3].text().startswith("예외 승인함")
    assert window.nav_buttons[4].isHidden()
    assert window.nav_buttons[5].text() == "⚙ 설정 · 로그인"
    assert window.nav_buttons[6].text() == "가격 · 노출 관리 (0)"
    assert window.stack.widget(1) is window.inventory_matrix
    assert window.stack.widget(2) is window.studio
    assert window.stack.widget(6) is window.optimization
    assert window.optimization.force_diagnose_button.text() == "⚡ 강제 진단 (수정일 무시)"
    window.close()
    _ = qapp


def test_forced_diagnosis_button_runs_its_dedicated_command(
    qapp: object, ledger_db: object
) -> None:
    calls: list[str] = []
    center = OptimizationCenter(
        ledger_db,  # type: ignore[arg-type]
        diagnose_command=lambda: calls.append("normal") or [],
        forced_diagnose_command=lambda: calls.append("forced") or [],
    )

    assert center.force_diagnose_button.isEnabled()
    center.force_diagnose_button.click()
    for _ in range(500):
        QTest.qWait(10)
        if center._active_task is None:
            break
    else:
        raise AssertionError("Forced optimization diagnosis did not finish")

    assert calls == ["forced"]
    center.close()
    _ = qapp


def test_optimization_center_edits_and_approves_proposal_to_dirty_sku(
    qapp: object, ledger_db: object
) -> None:
    uow = LedgerUnitOfWork(ledger_db)  # type: ignore[arg-type]
    sku = uow.register_sku(
        sku_code="NN-OPT-CENTER",
        content_uid="optimization-center-content",
        title="Brand 자켓 M",
        brand="Brand",
        size="M",
        category="자켓",
        base_list_price_krw=30_000,
    )
    for state in (SkuState.PHOTOGRAPHED, SkuState.ANALYZED, SkuState.LISTED):
        uow.transition_sku_state(
            sku.sku_id,
            state,
            event_type=f"TEST_{state.value}",
            actor="optimization_center_test",
        )
    sku_repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku = sku_repository.get_sku(sku.sku_id)
    assert sku is not None
    sku = sku_repository.update_sku(
        sku.sku_id,
        expected_lock_version=sku.lock_version,
        attributes={
            "hashtags": ["기존태그"],
            "bunjang_sync_dirty": False,
            "bunjang_price_evidence": {
                "recommended_krw": 30_000,
                "sample_count": 4,
                "query": "Brand 자켓",
                "pricing_steps": [
                    {
                        "stage": "기준가",
                        "basis": "국내 시세 P50",
                        "amount_krw": 30_000,
                    }
                ],
            },
        },
    )
    ListingRepository(ledger_db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="900000777",
        listed_price_krw=30_000,
        listing_status=ListingStatus.ACTIVE,
    )
    proposal = OptimizationProposalRepository(ledger_db).upsert_pending_proposal(
        sku_id=sku.sku_id,
        proposal_type="COMBINED",
        diagnosis_code="LOW_CONVERSION",
        reason_text="조회 40회 · 찜 0회 · 등록 12일",
        current_payload={
            "title": sku.title,
            "description": sku.description,
            "hashtags": ["기존태그"],
            "base_list_price_krw": 30_000,
            "metrics": {
                "age_days": 12,
                "views": 40,
                "likes": 0,
                "market_tier": "MAINSTREAM",
                "garment_season": "ALL_SEASON",
                "season_status": "SHOULDER",
            },
        },
        proposed_payload={
            "title": sku.title,
            "description": "[구매 포인트] Brand · 자켓 · M\n\n" + sku.description,
            "hashtags": ["기존태그", "Brand", "자켓"],
            "base_list_price_krw": 28_000,
        },
    )
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db  # type: ignore[assignment]
    center = OptimizationCenter(
        ledger_db,  # type: ignore[arg-type]
        diagnose_command=runtime.diagnose_bunjang_optimizations,
        approve_command=runtime.approve_optimization_proposal,
        reject_command=runtime.reject_optimization_proposal,
        apply_approved_command=runtime.apply_approved_optimization_proposals,
    )
    center.proposal_list.setCurrentRow(0)
    assert center.price_evidence_button.isEnabled()
    QTimer.singleShot(
        0,
        lambda: (
            center._price_evidence_dialog.accept()
            if center._price_evidence_dialog is not None
            else None
        ),
    )
    center.price_evidence_button.click()
    evidence_dialog = center._price_evidence_dialog
    assert evidence_dialog is not None
    assert evidence_dialog.steps_table.rowCount() == 1
    assert evidence_dialog.comparables_table.item(0, 0).text() == (
        "상세 매물 목록은 해당 상품 재분석 후 표시됩니다"
    )
    center.title_input.setText("Brand 자켓 M · 검색 강화")
    center.price_input.setValue(27_000)
    center.tags_input.setText("Brand, 자켓, M, 검색강화")
    center.description_input.setPlainText("[구매 포인트] 검색 강화\n상태 좋은 상품입니다.")
    center.approve_button.click()

    for _ in range(500):
        QTest.qWait(10)
        if center._active_task is None:
            break
    else:
        raise AssertionError("Optimization approval task did not finish")

    updated = SkuRepository(ledger_db).get_sku(sku.sku_id)  # type: ignore[arg-type]
    saved_proposal = OptimizationProposalRepository(ledger_db).get_proposal(proposal.proposal_id)
    assert updated is not None
    assert updated.title == "Brand 자켓 M· 검색 강화"
    assert updated.description == "[구매 포인트] 검색 강화\n상태 좋은 상품입니다."
    assert updated.base_list_price_krw == 27_000
    assert updated.attributes["hashtags"] == ["Brand", "자켓", "M", "검색강화"]
    assert updated.attributes["bunjang_sync_dirty"] is True
    assert set(updated.attributes["bunjang_dirty_fields"]) == {
        "title",
        "description",
        "tags",
        "price",
    }
    assert saved_proposal is not None and saved_proposal.status == "APPROVED"
    assert saved_proposal.proposed_payload["base_list_price_krw"] == 27_000
    center.close()
    _ = qapp


def test_optimization_center_shows_learned_sale_summary(qapp: object, ledger_db: object) -> None:
    uow = LedgerUnitOfWork(ledger_db)  # type: ignore[arg-type]
    sku = uow.register_sku(
        sku_code="NN-OPT-SUMMARY",
        content_uid="optimization-summary-content",
        title="Brand 코트 M",
        brand="Brand",
        size="M",
        category="코트",
        base_list_price_krw=100_000,
    )
    SaleOutcomeRepository(ledger_db).upsert_sale_outcome(  # type: ignore[arg-type]
        sku_id=sku.sku_id,
        channel_code="BUNJANG",
        brand="Brand",
        category="코트",
        market_tier="MAINSTREAM",
        initial_list_price_krw=100_000,
        final_sold_price_krw=90_000,
        days_to_sell=9,
        sold_at="2026-11-30T10:00:00+09:00",
        source="BUNJANG_SYNC",
    )

    center = OptimizationCenter(ledger_db)  # type: ignore[arg-type]

    assert center.learning_summary_label.text() == (
        "📊 판매 학습 누적 1건 (OS 1건 · 과거 이력 0건) · "
        "OS 평균 판매소요일 9.0일 · OS 평균 실현율 90%"
    )
    center.close()
    _ = qapp
