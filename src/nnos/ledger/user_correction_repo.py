"""Persistence and matching for user-confirmed catalog corrections."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from nnos.ledger.connection import LedgerDatabase

_GENERIC_UNLEARNABLE_BRANDS: frozenset[str] = frozenset(
    {
        "",
        "노브랜드",
        "빈티지",
        "보세",
        "기타",
        "미상",
        "미확인",
        "확인 필요",
        "확인필요",
        "unbranded",
        "nobrand",
        "no brand",
        "vintage",
        "unknown",
        "n/a",
        "na",
        "none",
        "null",
    }
)

_GENERIC_UNLEARNABLE_SIZES: frozenset[str] = frozenset(
    {
        "",
        "확인 필요",
        "확인필요",
        "미확인",
        "미상",
        "n/a",
        "na",
        "none",
        "null",
    }
)


def normalize_correction_value(value: object) -> str:
    """Normalize AI output for stable, field-independent correction matching."""
    return re.sub(r"\s+", " ", str(getattr(value, "value", value) or "")).strip().casefold()


def is_learnable_ai_value(field_name: str, ai_value: object) -> bool:
    """Reject generic/placeholder AI outputs so one edit never poisons unrelated SKUs."""
    ai_norm = normalize_correction_value(ai_value)
    if not ai_norm:
        return False
    compact = re.sub(r"\s+", "", ai_norm)
    if field_name == "brand":
        return (
            ai_norm not in _GENERIC_UNLEARNABLE_BRANDS
            and compact not in _GENERIC_UNLEARNABLE_BRANDS
        )
    if field_name == "size":
        return (
            ai_norm not in _GENERIC_UNLEARNABLE_SIZES
            and compact not in _GENERIC_UNLEARNABLE_SIZES
        )
    return True


class UserCorrectionRepository:
    """Store repeated user edits and resolve matching raw AI values."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    def record_correction(
        self,
        *,
        field_name: str,
        ai_value: object,
        user_value: object,
        context_brand: object = "",
        context_size_raw: object = "",
    ) -> None:
        ai_norm = normalize_correction_value(ai_value)
        corrected = str(getattr(user_value, "value", user_value) or "").strip()
        brand = str(context_brand or "").strip()
        size_raw = str(context_size_raw or "").strip()
        if not field_name or not ai_norm or not corrected:
            return
        if not is_learnable_ai_value(field_name, ai_value):
            return
        if ai_norm == normalize_correction_value(corrected):
            return
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO user_edit_corrections(
                    correction_id, field_name, ai_value_norm, user_value,
                    context_brand, context_size_raw, hit_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(field_name, ai_value_norm, user_value, context_brand, context_size_raw)
                DO UPDATE SET hit_count = user_edit_corrections.hit_count + 1,
                              updated_at = excluded.updated_at;
                """,
                (uuid4().hex, field_name, ai_norm, corrected, brand, size_raw, now),
            )

    def find_correction(
        self,
        *,
        field_name: str,
        ai_value: object,
        brand: object = "",
        size_raw: object = "",
        evidence: object = "",
    ) -> dict[str, Any] | None:
        """Find the strongest correction compatible with the product context."""
        ai_norm = normalize_correction_value(ai_value)
        if not ai_norm or not is_learnable_ai_value(field_name, ai_value):
            return None
        brand_norm = normalize_correction_value(brand)
        size_norm = normalize_correction_value(size_raw)
        evidence_norm = normalize_correction_value(evidence)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """SELECT field_name, ai_value_norm, user_value, context_brand,
                          context_size_raw, hit_count, updated_at
                   FROM user_edit_corrections
                   WHERE field_name = ? AND ai_value_norm = ?
                   ORDER BY hit_count DESC, updated_at DESC;""",
                (field_name, ai_norm),
            ).fetchall()
        candidates: list[tuple[int, dict[str, Any]]] = []
        for row in rows:
            context_brand = normalize_correction_value(row["context_brand"])
            context_size = normalize_correction_value(row["context_size_raw"])
            if context_brand and context_brand not in {brand_norm, ai_norm}:
                continue
            if (
                context_size
                and context_size not in {size_norm, ai_norm}
                and context_size not in evidence_norm
            ):
                continue
            score = int(row["hit_count"])
            score += 2 if context_brand else 0
            score += 2 if context_size else 0
            candidates.append((score, dict(row)))
        return max(candidates, key=lambda item: item[0])[1] if candidates else None


__all__ = ["UserCorrectionRepository", "is_learnable_ai_value", "normalize_correction_value"]
