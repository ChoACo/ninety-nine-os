from __future__ import annotations

from pathlib import Path

from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.optimization_repo import OptimizationProposalRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def test_proposal_upsert_approval_application_rejection_and_cooldown(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "optimization-proposals.sqlite3") as db:
        sku = LedgerUnitOfWork(db).register_sku(
            sku_code="NN-OPT-REPO",
            content_uid="optimization-repo-content",
            title="Test Jacket",
        )
        repository = OptimizationProposalRepository(db)
        base = {
            "sku_id": sku.sku_id,
            "proposal_type": "PRICE",
            "diagnosis_code": "PRICE_RESISTANCE",
            "reason_text": "조회가 충분하지만 미판매",
            "current_payload": {"base_list_price_krw": 30_000},
            "proposed_payload": {"base_list_price_krw": 27_000},
        }

        first = repository.upsert_pending_proposal(**base)  # type: ignore[arg-type]
        refreshed = repository.upsert_pending_proposal(
            **{**base, "reason_text": "최신 조회 지표로 갱신"}  # type: ignore[arg-type]
        )
        assert refreshed.proposal_id == first.proposal_id
        assert repository.pending_count() == 1
        assert refreshed.reason_text == "최신 조회 지표로 갱신"

        approved = repository.approve_proposal(
            first.proposal_id, {"base_list_price_krw": 26_000}
        )
        assert approved.status == "APPROVED"
        assert approved.proposed_payload["base_list_price_krw"] == 26_000
        applied = repository.mark_applied(first.proposal_id)
        assert applied.status == "APPLIED"
        assert repository.is_recently_applied(
            sku.sku_id, "PRICE_RESISTANCE", within_days=14
        )
        resurrected = repository.upsert_pending_proposal(**base)  # type: ignore[arg-type]
        assert resurrected.proposal_id == first.proposal_id
        assert resurrected.status == "APPLIED"
        assert repository.pending_count() == 0

        rejected = repository.upsert_pending_proposal(
            **{
                **base,
                "diagnosis_code": "LOW_EXPOSURE",
                "proposal_type": "TAGS",
            }  # type: ignore[arg-type]
        )
        repository.reject_proposal(rejected.proposal_id, "태그 변경 보류")
        assert repository.is_recently_rejected(
            sku.sku_id, "LOW_EXPOSURE", within_days=14
        )
        assert [item.status for item in repository.list_proposals("REJECTED")] == [
            "REJECTED"
        ]

