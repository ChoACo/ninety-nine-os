"""Ledger repository for operator-reviewed listing optimization proposals."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal, cast

from nnos.domain.entities import generate_id, kst_now, kst_now_iso
from nnos.ledger.connection import LedgerDatabase

ProposalType = Literal["PRICE", "TITLE", "DESCRIPTION", "TAGS", "COMBINED"]
DiagnosisCode = Literal[
    "PRICE_RESISTANCE", "LOW_EXPOSURE", "LOW_CONVERSION", "SEASON_READY"
]
ProposalStatus = Literal["PENDING", "APPROVED", "APPLIED", "REJECTED"]

_PROPOSAL_TYPES = frozenset({"PRICE", "TITLE", "DESCRIPTION", "TAGS", "COMBINED"})
_DIAGNOSIS_CODES = frozenset(
    {"PRICE_RESISTANCE", "LOW_EXPOSURE", "LOW_CONVERSION", "SEASON_READY"}
)
_STATUSES = frozenset({"PENDING", "APPROVED", "APPLIED", "REJECTED"})


@dataclass(frozen=True, slots=True)
class OptimizationProposal:
    proposal_id: str
    sku_id: str
    proposal_type: ProposalType
    diagnosis_code: DiagnosisCode
    reason_text: str
    current_payload: dict[str, Any]
    proposed_payload: dict[str, Any]
    status: ProposalStatus
    rejected_reason: str
    created_at: str
    resolved_at: str | None


def _json_payload(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), ensure_ascii=False, sort_keys=True)


def _decode_payload(value: object) -> dict[str, Any]:
    try:
        decoded = json.loads(str(value or "{}"))
    except (TypeError, json.JSONDecodeError):
        return {}
    return dict(decoded) if isinstance(decoded, Mapping) else {}


class OptimizationProposalRepository:
    """Persist proposal lifecycle transitions and recent user rejections."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    @staticmethod
    def _validate_type(value: str, allowed: frozenset[str], label: str) -> str:
        if value not in allowed:
            raise ValueError(f"Unsupported optimization {label}: {value}")
        return value

    @staticmethod
    def _from_row(row: Mapping[str, Any]) -> OptimizationProposal:
        return OptimizationProposal(
            proposal_id=str(row["proposal_id"]),
            sku_id=str(row["sku_id"]),
            proposal_type=cast(ProposalType, str(row["proposal_type"])),
            diagnosis_code=cast(DiagnosisCode, str(row["diagnosis_code"])),
            reason_text=str(row["reason_text"] or ""),
            current_payload=_decode_payload(row["current_payload_json"]),
            proposed_payload=_decode_payload(row["proposed_payload_json"]),
            status=cast(ProposalStatus, str(row["status"])),
            rejected_reason=str(row["rejected_reason"] or ""),
            created_at=str(row["created_at"]),
            resolved_at=(str(row["resolved_at"]) if row["resolved_at"] else None),
        )

    def upsert_pending_proposal(
        self,
        *,
        sku_id: str,
        proposal_type: ProposalType,
        diagnosis_code: DiagnosisCode,
        reason_text: str,
        current_payload: Mapping[str, Any],
        proposed_payload: Mapping[str, Any],
    ) -> OptimizationProposal:
        self._validate_type(proposal_type, _PROPOSAL_TYPES, "proposal type")
        self._validate_type(diagnosis_code, _DIAGNOSIS_CODES, "diagnosis code")
        now = kst_now_iso()
        with self.db.write_transaction() as conn:
            existing = conn.execute(
                """
                SELECT proposal_id FROM optimization_proposals
                WHERE sku_id = ? AND diagnosis_code = ? AND status = 'PENDING'
                ORDER BY created_at DESC LIMIT 1;
                """,
                (sku_id, diagnosis_code),
            ).fetchone()
            if existing is not None:
                proposal_id = str(existing["proposal_id"])
                conn.execute(
                    """
                    UPDATE optimization_proposals
                    SET proposal_type = ?, reason_text = ?, current_payload_json = ?,
                        proposed_payload_json = ?, created_at = ?
                    WHERE proposal_id = ? AND status = 'PENDING';
                    """,
                    (
                        proposal_type,
                        reason_text,
                        _json_payload(current_payload),
                        _json_payload(proposed_payload),
                        now,
                        proposal_id,
                    ),
                )
            else:
                proposal_id = generate_id("opt")
                conn.execute(
                    """
                    INSERT INTO optimization_proposals (
                        proposal_id, sku_id, proposal_type, diagnosis_code, reason_text,
                        current_payload_json, proposed_payload_json, status,
                        rejected_reason, created_at, resolved_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', '', ?, NULL);
                    """,
                    (
                        proposal_id,
                        sku_id,
                        proposal_type,
                        diagnosis_code,
                        reason_text,
                        _json_payload(current_payload),
                        _json_payload(proposed_payload),
                        now,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM optimization_proposals WHERE proposal_id = ?;",
                (proposal_id,),
            ).fetchone()
            assert row is not None
            return self._from_row(row)

    def get_proposal(self, proposal_id: str) -> OptimizationProposal | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM optimization_proposals WHERE proposal_id = ?;",
                (proposal_id,),
            ).fetchone()
        return self._from_row(row) if row is not None else None

    def list_proposals(
        self, status: ProposalStatus | str | None = None
    ) -> list[OptimizationProposal]:
        if status is not None:
            self._validate_type(status, _STATUSES, "status")
        with self.db.read_connection() as conn:
            rows = (
                conn.execute(
                    """
                    SELECT * FROM optimization_proposals
                    WHERE status = ? ORDER BY created_at DESC, proposal_id DESC;
                    """,
                    (status,),
                ).fetchall()
                if status is not None
                else conn.execute(
                    """
                    SELECT * FROM optimization_proposals
                    ORDER BY created_at DESC, proposal_id DESC;
                    """
                ).fetchall()
            )
        return [self._from_row(row) for row in rows]

    def pending_count(self) -> int:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM optimization_proposals WHERE status = 'PENDING';"
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def has_approved_proposal(
        self, sku_id: str, diagnosis_code: DiagnosisCode | str
    ) -> bool:
        self._validate_type(diagnosis_code, _DIAGNOSIS_CODES, "diagnosis code")
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM optimization_proposals
                WHERE sku_id = ? AND diagnosis_code = ? AND status = 'APPROVED'
                LIMIT 1;
                """,
                (sku_id, diagnosis_code),
            ).fetchone()
        return row is not None

    def approve_proposal(
        self,
        proposal_id: str,
        edited_payload: Mapping[str, Any] | None = None,
    ) -> OptimizationProposal:
        with self.db.write_transaction() as conn:
            if edited_payload is None:
                cursor = conn.execute(
                    """
                    UPDATE optimization_proposals
                    SET status = 'APPROVED', resolved_at = ?
                    WHERE proposal_id = ? AND status = 'PENDING';
                    """,
                    (kst_now_iso(), proposal_id),
                )
            else:
                cursor = conn.execute(
                    """
                    UPDATE optimization_proposals
                    SET proposed_payload_json = ?, status = 'APPROVED', resolved_at = ?
                    WHERE proposal_id = ? AND status = 'PENDING';
                    """,
                    (_json_payload(edited_payload), kst_now_iso(), proposal_id),
                )
            if cursor.rowcount != 1:
                raise ValueError(f"Pending optimization proposal not found: {proposal_id}")
            row = conn.execute(
                "SELECT * FROM optimization_proposals WHERE proposal_id = ?;",
                (proposal_id,),
            ).fetchone()
            assert row is not None
            return self._from_row(row)

    def mark_applied(self, proposal_id: str) -> OptimizationProposal:
        with self.db.write_transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE optimization_proposals
                SET status = 'APPLIED', resolved_at = ?
                WHERE proposal_id = ? AND status = 'APPROVED';
                """,
                (kst_now_iso(), proposal_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Approved optimization proposal not found: {proposal_id}")
            row = conn.execute(
                "SELECT * FROM optimization_proposals WHERE proposal_id = ?;",
                (proposal_id,),
            ).fetchone()
            assert row is not None
            return self._from_row(row)

    def reject_proposal(
        self, proposal_id: str, reason: str = ""
    ) -> OptimizationProposal:
        with self.db.write_transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE optimization_proposals
                SET status = 'REJECTED', rejected_reason = ?, resolved_at = ?
                WHERE proposal_id = ? AND status = 'PENDING';
                """,
                (reason.strip(), kst_now_iso(), proposal_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Pending optimization proposal not found: {proposal_id}")
            row = conn.execute(
                "SELECT * FROM optimization_proposals WHERE proposal_id = ?;",
                (proposal_id,),
            ).fetchone()
            assert row is not None
            return self._from_row(row)

    def is_recently_rejected(
        self, sku_id: str, diagnosis_code: DiagnosisCode | str, within_days: int = 14
    ) -> bool:
        self._validate_type(diagnosis_code, _DIAGNOSIS_CODES, "diagnosis code")
        safe_days = max(0, int(within_days))
        cutoff = (kst_now() - timedelta(days=safe_days)).isoformat(timespec="milliseconds")
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM optimization_proposals
                WHERE sku_id = ? AND diagnosis_code = ? AND status = 'REJECTED'
                  AND resolved_at >= ?
                LIMIT 1;
                """,
                (sku_id, diagnosis_code, cutoff),
            ).fetchone()
        return row is not None


__all__ = [
    "DiagnosisCode",
    "OptimizationProposal",
    "OptimizationProposalRepository",
    "ProposalStatus",
    "ProposalType",
]
