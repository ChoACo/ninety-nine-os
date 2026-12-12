from __future__ import annotations

import threading
from datetime import datetime

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMessageBox, QSpinBox

from nnos.bootstrap import NnosRuntime
from nnos.channels.band.planner import next_band_reservation_datetime
from nnos.domain.entities import KST
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, OutboxJobType, SkuState
from nnos.hud.app import MissionControlWindow
from nnos.hud.views.optimization_center import OptimizationCenter
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.optimization_repo import OptimizationProposalRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def test_mission_control_uses_workflow_navigation_and_inventory_matrix(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    window = MissionControlWindow(ledger_db)  # type: ignore[arg-type]
    monkeypatch.setattr(window.inventory_matrix, "reload", lambda *_args: None)  # type: ignore[attr-defined]
    monkeypatch.setattr(window.optimization, "refresh", lambda *_args: None)  # type: ignore[attr-defined]

    assert window.nav_buttons[0].text() == "📊 관제 대시보드"
    assert window.nav_buttons[1].text() == "🎨 상품 작업실"
    assert window.nav_buttons[2].text() == "📦 통합 관리"
    assert window.nav_buttons[3].text() == "⚡ 번개장터"
    assert window.nav_buttons[4].text() == "🟢 네이버밴드"
    assert window.nav_buttons[5].text() == "⚙ 설정 · 로그인"
    assert window.stack.widget(0) is window.dashboard_hub
    assert window.stack.widget(1) is window.studio
    assert window.stack.widget(2) is window.inventory_matrix
    assert window.stack.widget(3) is window.bunjang_workspace
    assert window.stack.widget(4) is window.band_workspace
    expected_views = (
        window.dashboard_hub,
        window.studio,
        window.inventory_matrix,
        window.bunjang_workspace,
        window.band_workspace,
        window.settings,
    )
    for menu_index, expected_view in enumerate(expected_views):
        window.nav_buttons[menu_index].click()
        assert window.stack.currentWidget() is expected_view
    assert window.optimization.force_diagnose_button.text() == "⚡ 강제 진단 (수정일 무시)"
    window._open_workspace_tab(3, 1)
    assert window.optimization.subtabs.tabText(0) == "📊 번개 가격 · 노출 제안"
    assert window.optimization.subtabs.tabText(1) == "🏷 밴드 저가 처분 추천 (15~60벌)"
    window.close()
    _ = qapp


def test_mission_control_does_not_prewarm_chrome_but_keeps_safe_shutdown(
    qapp: object, ledger_db: object
) -> None:
    class Transport:
        def __init__(self) -> None:
            self.open_calls: list[bool] = []
            self.attention_callback: object | None = None

        def open(self, *, background: bool = False) -> None:
            self.open_calls.append(background)

        def bring_to_foreground(self) -> None:
            return

        def send_to_background(self) -> None:
            return

    transport = Transport()

    class Registry:
        @staticmethod
        def get(_channel: ChannelCode, _account_id: str) -> object:
            return type("Adapter", (), {"transport": transport})()

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db  # type: ignore[assignment]
    runtime.channel_registry = Registry()  # type: ignore[assignment]
    shutdown_calls: list[str] = []
    window = MissionControlWindow(
        ledger_db,  # type: ignore[arg-type]
        runtime=runtime,
        shutdown_command=lambda: None,
        session_shutdown_command=lambda: shutdown_calls.append("closed"),
    )
    QTest.qWait(20)

    assert transport.open_calls == []
    window.close()
    assert shutdown_calls == ["closed"]
    _ = qapp


def test_optimization_center_bulk_approves_pending_with_one_click(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    from conftest import create_sku

    sku_ids = [
        create_sku(ledger_db, "BULK-APPROVE-A"),  # type: ignore[arg-type]
        create_sku(ledger_db, "BULK-APPROVE-B"),  # type: ignore[arg-type]
    ]
    repository = OptimizationProposalRepository(ledger_db)  # type: ignore[arg-type]
    for index, sku_id in enumerate(sku_ids):
        repository.upsert_pending_proposal(
            sku_id=sku_id,
            proposal_type="PRICE",
            diagnosis_code="PRICE_RESISTANCE",
            reason_text=f"일괄 승인 테스트 {index}",
            current_payload={"base_list_price_krw": 30_000},
            proposed_payload={"base_list_price_krw": 27_000},
        )
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db  # type: ignore[assignment]
    prompts: list[str] = []
    monkeypatch.setattr(  # type: ignore[attr-defined]
        QMessageBox,
        "question",
        lambda _parent, _title, text, *_args, **_kwargs: (
            prompts.append(text) or QMessageBox.StandardButton.Yes
        ),
    )
    center = OptimizationCenter(
        ledger_db,  # type: ignore[arg-type]
        approve_all_command=runtime.approve_all_pending_optimization_proposals,
        apply_approved_command=runtime.apply_approved_optimization_proposals,
    )

    assert center.apply_approved_button.text() == "🚀 승인 건 번개 일괄 반영 (0)"
    center.approve_all_button.click()
    for _ in range(500):
        QTest.qWait(10)
        if center._active_task is None:
            break
    else:
        raise AssertionError("Bulk optimization approval did not finish")

    assert prompts == ["2건을 모두 원장에 승인 반영할까요?"]
    approved = repository.list_proposals("APPROVED")
    assert {proposal.sku_id for proposal in approved} == set(sku_ids)
    assert repository.pending_count() == 0
    assert center.apply_approved_button.text() == "🚀 승인 건 번개 일괄 반영 (2)"
    assert center.apply_approved_button.isEnabled()
    center.close()
    _ = qapp


def test_optimization_progress_bar_updates_during_bulk_approval_and_apply(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    from conftest import create_sku

    sku_id = create_sku(ledger_db, "OPT-PROGRESS")  # type: ignore[arg-type]
    proposals = OptimizationProposalRepository(ledger_db)  # type: ignore[arg-type]
    proposal = proposals.upsert_pending_proposal(
        sku_id=sku_id,
        proposal_type="PRICE",
        diagnosis_code="PRICE_RESISTANCE",
        reason_text="진행률 테스트",
        current_payload={"base_list_price_krw": 30_000},
        proposed_payload={"base_list_price_krw": 27_000},
    )
    monkeypatch.setattr(  # type: ignore[attr-defined]
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )

    def run_slow_task(
        center: OptimizationCenter,
        action: str,
        *,
        expected_label: str,
    ) -> None:
        progress_sent = threading.Event()
        continue_task = threading.Event()

        def operation(*, progress_callback: object) -> dict[str, int]:
            callback = progress_callback
            callback(3, 25, expected_label)  # type: ignore[operator]
            progress_sent.set()
            assert continue_task.wait(timeout=3)
            return {"approved_count": 1, "failed_count": 0}

        if action == "approve":
            center._approve_all_command = operation
            center.refresh_pending_count()
            center.approve_all_pending()
        else:
            center._apply_approved_command = operation
            center.apply_approved_button.setEnabled(True)
            center.apply_approved()

        assert progress_sent.wait(timeout=2)
        for _ in range(100):
            QTest.qWait(5)
            if center.progress_label.text().endswith("(3/25)"):
                break
        assert center.progress_label.text() == f"{expected_label} (3/25)"
        assert center.progress_bar.maximum() == 25
        assert center.progress_bar.value() == 3
        continue_task.set()
        for _ in range(500):
            QTest.qWait(10)
            if center._active_task is None:
                break
        else:
            raise AssertionError("Optimization task did not finish")
        assert center.progress_bar.value() == 100
        assert "완료" in center.progress_label.text()

    center = OptimizationCenter(ledger_db)  # type: ignore[arg-type]
    run_slow_task(center, "approve", expected_label="승인 중...")
    if center._result_dialog is not None:
        center._result_dialog.close()
    center.close()

    proposals.approve_proposal(proposal.proposal_id)
    apply_center = OptimizationCenter(ledger_db)  # type: ignore[arg-type]
    run_slow_task(apply_center, "apply", expected_label="번개 반영 중...")
    if apply_center._result_dialog is not None:
        apply_center._result_dialog.close()
    apply_center.close()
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


def test_cheap_listing_price_approval_accepts_five_thousand_floor(
    ledger_db: object,
) -> None:
    uow = LedgerUnitOfWork(ledger_db)  # type: ignore[arg-type]
    sku = uow.register_sku(
        sku_code="NN-OPT-CHEAP-FLOOR",
        content_uid="optimization-cheap-floor-content",
        title="보세 기본 티셔츠",
        brand="노브랜드",
        size="M",
        category="티셔츠",
        base_list_price_krw=12_000,
    )
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku = repository.get_sku(sku.sku_id)
    assert sku is not None
    sku = repository.update_sku(
        sku.sku_id,
        expected_lock_version=sku.lock_version,
        attributes={"rarity_class": "CHEAP_NOBRAND"},
    )
    proposal = OptimizationProposalRepository(ledger_db).upsert_pending_proposal(
        sku_id=sku.sku_id,
        proposal_type="PRICE",
        diagnosis_code="PRICE_RESISTANCE",
        reason_text="보세 상품의 가격 조정 제안",
        current_payload={"base_list_price_krw": 12_000},
        proposed_payload={"base_list_price_krw": 5_000},
    )
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db  # type: ignore[assignment]

    result = runtime.approve_optimization_proposal(proposal.proposal_id)

    approved = SkuRepository(ledger_db).get_sku(sku.sku_id)  # type: ignore[arg-type]
    assert result["proposal"].status == "APPROVED"
    assert approved is not None and approved.base_list_price_krw == 5_000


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


def test_band_disposal_tab_queues_only_selected_skus_and_persists_edited_price(
    qapp: object, ledger_db: object
) -> None:
    uow = LedgerUnitOfWork(ledger_db)  # type: ignore[arg-type]
    sku_repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku_ids: dict[str, str] = {}
    for suffix, gender in (("WOMAN", GenderTarget.WOMEN), ("MAN", GenderTarget.MEN)):
        sku = uow.register_sku(
            sku_code=f"NN-BAND-APPROVAL-{suffix}",
            content_uid=f"band-approval-{suffix}",
            title=f"처분 추천 {suffix}",
            gender_target=gender,
            category="상의",
            base_list_price_krw=30_000,
        )
        for state in (SkuState.PHOTOGRAPHED, SkuState.ANALYZED, SkuState.LISTED):
            uow.transition_sku_state(
                sku.sku_id,
                state,
                event_type=f"TEST_{state.value}",
                actor="band_disposal_test",
            )
        current = sku_repository.get_sku(sku.sku_id)
        assert current is not None
        sku_repository.update_sku(
            sku.sku_id,
            expected_lock_version=current.lock_version,
            attributes={"market_tier": "NON_MAINSTREAM", "bunjang_views": 0},
        )
        sku_ids[suffix] = sku.sku_id

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db  # type: ignore[assignment]
    fixed_now = datetime(2026, 12, 7, 7, 24, tzinfo=KST)
    center = OptimizationCenter(
        ledger_db,  # type: ignore[arg-type]
        approve_band_disposal_command=lambda prices: runtime.approve_band_disposal_reservations(
            prices, now_kst=fixed_now
        ),
    )
    center.subtabs.setCurrentIndex(1)
    center.generate_band_recommendations()
    for _ in range(500):
        QTest.qWait(10)
        if center._active_task is None:
            break
    else:
        raise AssertionError("Band disposal recommendations did not finish")
    assert center.band_recommendation_table.rowCount() == 2

    for row in range(center.band_recommendation_table.rowCount()):
        selection = center.band_recommendation_table.item(row, 0)
        assert selection is not None
        sku_id = str(selection.data(Qt.ItemDataRole.UserRole))
        selection.setCheckState(
            Qt.CheckState.Checked
            if sku_id == sku_ids["WOMAN"]
            else Qt.CheckState.Unchecked
        )
        if sku_id == sku_ids["WOMAN"]:
            schedule = center.band_recommendation_table.item(row, 6)
            assert schedule is not None and schedule.text()
            price = center.band_recommendation_table.cellWidget(row, 7)
            assert isinstance(price, QSpinBox)
            price.setValue(4_000)

    center.approve_band_reservations_button.click()
    for _ in range(500):
        QTest.qWait(10)
        if center._active_task is None:
            break
    else:
        raise AssertionError("Band disposal reservation approval did not finish")

    selected = sku_repository.get_sku(sku_ids["WOMAN"])
    unselected = sku_repository.get_sku(sku_ids["MAN"])
    assert selected is not None and selected.band_list_price_krw == 4_000
    assert unselected is not None and unselected.band_list_price_krw == 0
    jobs = [
        job
        for job in OutboxRepository(ledger_db).list_jobs()
        if job.channel_code == ChannelCode.BAND and job.job_type == OutboxJobType.PUBLISH
    ]
    assert len(jobs) == 1
    assert jobs[0].sku_id == sku_ids["WOMAN"]
    assert jobs[0].payload["price_krw"] == 4_000
    assert jobs[0].payload["scheduled_for_kst"] == (
        next_band_reservation_datetime(fixed_now).isoformat(timespec="seconds")
    )
    assert center._band_result_dialog is not None
    center._band_result_dialog.close()
    center.close()
    _ = qapp
