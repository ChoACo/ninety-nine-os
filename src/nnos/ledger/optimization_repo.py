"""Ledger repository for operator-reviewed listing optimization proposals."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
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
RECENT_APPLIED_DAYS = 14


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


def _payload_price(payload: Mapping[str, Any]) -> int | None:
    value = payload.get("base_list_price_krw")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _price_must_fall_further(
    proposed_payload: Mapping[str, Any], applied: OptimizationProposal
) -> bool:
    """A new PENDING row is only justified when its target is a deeper markdown."""
    proposed_price = _payload_price(proposed_payload)
    applied_target = _payload_price(applied.proposed_payload)
    return (
        proposed_price is not None
        and applied_target is not None
        and proposed_price < applied_target
    )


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
        now: datetime | None = None,
    ) -> OptimizationProposal:
        self._validate_type(proposal_type, _PROPOSAL_TYPES, "proposal type")
        self._validate_type(diagnosis_code, _DIAGNOSIS_CODES, "diagnosis code")
        now_iso = kst_now_iso()
        applied_cutoff = (
            (now or kst_now()) - timedelta(days=RECENT_APPLIED_DAYS)
        ).isoformat(timespec="milliseconds")
        with self.db.write_transaction() as conn:
            recently_applied = conn.execute(
                """
                SELECT * FROM optimization_proposals
                WHERE sku_id = ? AND diagnosis_code = ? AND status = 'APPLIED'
                  AND resolved_at >= ?
                ORDER BY resolved_at DESC, proposal_id DESC LIMIT 1;
                """,
                (sku_id, diagnosis_code, applied_cutoff),
            ).fetchone()
            if recently_applied is not None:
                applied = self._from_row(recently_applied)
                if not _price_must_fall_further(proposed_payload, applied):
                    # Never resurrect a freshly applied diagnosis as duplicate PENDING.
                    return applied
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
                        now_iso,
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
                        now_iso,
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


    def status_counts(self) -> dict[str, int]:
        """Return proposal counts grouped by status in one query."""
        counts = {"PENDING": 0, "APPROVED": 0, "APPLIED": 0, "REJECTED": 0}
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM optimization_proposals GROUP BY status;"
            ).fetchall()
        for row in rows:
            key = str(row["status"] or "")
            if key in counts:
                counts[key] = int(row["cnt"] or 0)
        return counts

    def delete_proposals(self, proposal_ids: Sequence[str]) -> int:
        """Permanently delete the specified optimization proposal rows."""
        targets = tuple(dict.fromkeys(str(pid).strip() for pid in proposal_ids if str(pid).strip()))
        if not targets:
            return 0
        placeholders = ",".join("?" for _ in targets)
        with self.db.write_transaction() as conn:
            cursor = conn.execute(
                f"DELETE FROM optimization_proposals WHERE proposal_id IN ({placeholders});",
                targets,
            )
            return int(cursor.rowcount or 0)

    def clear_proposals(self, status: ProposalStatus | str | None = None) -> int:
        """Delete all proposals matching *status* (or every proposal if None)."""
        if status is not None:
            self._validate_type(status, _STATUSES, "status")
        with self.db.write_transaction() as conn:
            if status is None:
                cursor = conn.execute("DELETE FROM optimization_proposals;")
            else:
                cursor = conn.execute(
                    "DELETE FROM optimization_proposals WHERE status = ?;",
                    (status,),
                )
            return int(cursor.rowcount or 0)

    def approved_count(self) -> int:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM optimization_proposals WHERE status = 'APPROVED';"
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def list_proposals_for_skus(
        self,
        sku_ids: Sequence[str],
        status: ProposalStatus | str | None = None,
    ) -> list[OptimizationProposal]:
        """Read only the proposals touched by one incremental ledger event."""
        requested = tuple(dict.fromkeys(str(sku_id) for sku_id in sku_ids if str(sku_id)))
        if not requested:
            return []
        if status is not None:
            self._validate_type(status, _STATUSES, "status")
        placeholders = ",".join("?" for _ in requested)
        sql = (
            f"SELECT * FROM optimization_proposals WHERE sku_id IN ({placeholders})"
        )
        params: list[object] = list(requested)
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC, proposal_id DESC;"
        with self.db.read_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._from_row(row) for row in rows]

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

    def update_pending_proposed_payload(
        self,
        proposal_id: str,
        proposed_payload: Mapping[str, Any],
        *,
        reason_suffix: str = "",
    ) -> OptimizationProposal:
        """Update a PENDING proposal's proposed_payload (e.g. after AI rewriting)."""
        with self.db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT reason_text FROM optimization_proposals "
                "WHERE proposal_id = ? AND status = 'PENDING';",
                (proposal_id,),
            ).fetchone()
            if existing is None:
                raise ValueError(f"Pending optimization proposal not found: {proposal_id}")
            reason = str(existing["reason_text"] or "")
            if reason_suffix and reason_suffix not in reason:
                reason = f"{reason} · {reason_suffix}".strip(" ·")
            conn.execute(
                """
                UPDATE optimization_proposals
                SET proposed_payload_json = ?, reason_text = ?
                WHERE proposal_id = ? AND status = 'PENDING';
                """,
                (_json_payload(proposed_payload), reason, proposal_id),
            )
            row = conn.execute(
                "SELECT * FROM optimization_proposals WHERE proposal_id = ?;",
                (proposal_id,),
            ).fetchone()
            assert row is not None
            return self._from_row(row)

    def mark_applied(
        self,
        proposal_id: str,
        *,
        baseline: Mapping[str, Any] | None = None,
    ) -> OptimizationProposal:
        now_iso = kst_now_iso()
        with self.db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT current_payload_json FROM optimization_proposals "
                "WHERE proposal_id = ? AND status = 'APPROVED';",
                (proposal_id,),
            ).fetchone()
            if existing is None:
                raise ValueError(f"Approved optimization proposal not found: {proposal_id}")
            current_payload = _decode_payload(existing["current_payload_json"])
            if baseline is not None:
                current_payload["applied_baseline"] = {
                    **dict(baseline),
                    "applied_at": now_iso,
                }
            elif "applied_baseline" not in current_payload:
                metrics = current_payload.get("metrics")
                m = metrics if isinstance(metrics, Mapping) else {}
                current_payload["applied_baseline"] = {
                    "views": m.get("views", 0),
                    "likes": m.get("likes", 0),
                    "price_krw": current_payload.get("base_list_price_krw", 0),
                    "applied_at": now_iso,
                }
            cursor = conn.execute(
                """
                UPDATE optimization_proposals
                SET status = 'APPLIED', current_payload_json = ?, resolved_at = ?
                WHERE proposal_id = ? AND status = 'APPROVED';
                """,
                (_json_payload(current_payload), now_iso, proposal_id),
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

    def is_recently_applied(
        self,
        sku_id: str,
        diagnosis_code: DiagnosisCode | str,
        within_days: int = 14,
        *,
        now: datetime | None = None,
    ) -> bool:
        self._validate_type(diagnosis_code, _DIAGNOSIS_CODES, "diagnosis code")
        safe_days = max(0, int(within_days))
        cutoff = ((now or kst_now()) - timedelta(days=safe_days)).isoformat(
            timespec="milliseconds"
        )
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM optimization_proposals
                WHERE sku_id = ? AND diagnosis_code = ? AND status = 'APPLIED'
                  AND resolved_at >= ?
                LIMIT 1;
                """,
                (sku_id, diagnosis_code, cutoff),
            ).fetchone()
        return row is not None

    def recently_applied_proposal(
        self,
        sku_id: str,
        diagnosis_code: DiagnosisCode | str,
        within_days: int = 14,
        *,
        now: datetime | None = None,
    ) -> OptimizationProposal | None:
        self._validate_type(diagnosis_code, _DIAGNOSIS_CODES, "diagnosis code")
        safe_days = max(0, int(within_days))
        cutoff = ((now or kst_now()) - timedelta(days=safe_days)).isoformat(
            timespec="milliseconds"
        )
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM optimization_proposals
                WHERE sku_id = ? AND diagnosis_code = ? AND status = 'APPLIED'
                  AND resolved_at >= ?
                ORDER BY resolved_at DESC, proposal_id DESC LIMIT 1;
                """,
                (sku_id, diagnosis_code, cutoff),
            ).fetchone()
        return self._from_row(row) if row is not None else None


__all__ = [
    "DiagnosisCode",
    "OptimizationProposal",
    "OptimizationProposalRepository",
    "ProposalStatus",
    "ProposalType",
]
