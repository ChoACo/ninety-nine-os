"""SQLite repositories for learned photo boundaries and hash-keyed shot results."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nnos.ledger.connection import LedgerDatabase

VALID_SHOT_TYPES = frozenset(
    {"FRONT", "BACK", "UPPER", "DETAIL", "DEFECT", "TAG", "CARE_LABEL", "ETC", "UNKNOWN"}
)


class GroupingCacheRepository:
    """Persist user Cut/Merge feedback and image classification by content hash."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    @staticmethod
    def sha256_file(path: str | Path) -> str:
        digest = hashlib.sha256()
        with Path(path).open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def get_classification(self, sha256: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM image_shot_classification_cache WHERE sha256 = ?;",
                (sha256.lower(),),
            ).fetchone()
        return dict(row) if row is not None else None

    def cache_classification(
        self,
        *,
        sha256: str,
        shot_type: object,
        confidence: float,
        rotation_degrees: int = 0,
        rotation_confidence: float = 0.0,
        model: str = "",
    ) -> None:
        normalized_type = str(getattr(shot_type, "value", shot_type)).upper()
        if normalized_type not in VALID_SHOT_TYPES:
            raise ValueError(f"Unsupported shot type: {normalized_type}")
        if rotation_degrees not in {0, 90, 180, 270}:
            raise ValueError("rotation_degrees must be one of 0, 90, 180, 270")
        confidence = float(confidence)
        rotation_confidence = float(rotation_confidence)
        if not 0.0 <= confidence <= 1.0:
            raise ValueError("confidence must be between 0 and 1")
        if not 0.0 <= rotation_confidence <= 1.0:
            raise ValueError("rotation_confidence must be between 0 and 1")
        if len(sha256) != 64 or any(char not in "0123456789abcdefABCDEF" for char in sha256):
            raise ValueError("sha256 must be a 64-character hexadecimal digest")
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO image_shot_classification_cache(
                    sha256, shot_type, confidence, rotation_degrees,
                    rotation_confidence, model, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    shot_type = excluded.shot_type,
                    confidence = excluded.confidence,
                    rotation_degrees = excluded.rotation_degrees,
                    rotation_confidence = excluded.rotation_confidence,
                    model = excluded.model,
                    updated_at = excluded.updated_at;
                """,
                (
                    sha256.lower(),
                    normalized_type,
                    confidence,
                    rotation_degrees,
                    rotation_confidence,
                    model.strip(),
                    now,
                ),
            )

    def learn_boundaries(
        self,
        image_hashes: Iterable[str],
        shot_types: Iterable[str],
        cut_after_indices: Iterable[int],
    ) -> int:
        hashes = [value.lower() for value in image_hashes]
        types = [value.upper() for value in shot_types]
        if len(hashes) != len(types):
            raise ValueError("Image hashes and shot types must have matching lengths")
        if any(value not in VALID_SHOT_TYPES for value in types):
            raise ValueError("shot_types contains an unsupported value")
        cuts = {int(index) for index in cut_after_indices}
        if any(index < 0 or index >= len(hashes) - 1 for index in cuts):
            raise ValueError("cut index is outside the image sequence")
        now = datetime.now(UTC).isoformat(timespec="seconds")
        learned = 0
        with self.db.write_transaction() as conn:
            for index in range(len(hashes) - 1):
                if not hashes[index] or not hashes[index + 1]:
                    continue
                is_cut = int(index in cuts)
                conn.execute(
                    """
                    INSERT INTO grouping_boundary_history(
                        after_image_sha256, before_image_sha256,
                        after_shot_type, before_shot_type, is_cut,
                        confirmation_count, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(after_image_sha256, before_image_sha256) DO UPDATE SET
                        after_shot_type = excluded.after_shot_type,
                        before_shot_type = excluded.before_shot_type,
                        confirmation_count = CASE
                            WHEN grouping_boundary_history.is_cut = excluded.is_cut
                            THEN grouping_boundary_history.confirmation_count + 1
                            ELSE 1
                        END,
                        is_cut = excluded.is_cut,
                        updated_at = excluded.updated_at;
                    """,
                    (hashes[index], hashes[index + 1], types[index], types[index + 1], is_cut, now),
                )
                learned += 1
        return learned

    def record_boundary_decision(
        self,
        *,
        after_image_sha256: str,
        before_image_sha256: str,
        after_shot_type: str,
        before_shot_type: str,
        is_cut: bool,
    ) -> None:
        """Record one user-confirmed adjacent Cut/Merge transition."""
        self.learn_boundaries(
            (after_image_sha256, before_image_sha256),
            (after_shot_type, before_shot_type),
            (0,) if is_cut else (),
        )

    def get_learned_decisions(
        self,
        image_hashes: Iterable[str],
        shot_types: Iterable[str],
    ) -> dict[int, bool]:
        hashes = [value.lower() for value in image_hashes]
        types = [value.upper() for value in shot_types]
        if len(hashes) != len(types):
            raise ValueError("Image hashes and shot types must have matching lengths")
        with self.db.read_connection() as conn:
            exact_rows = conn.execute(
                "SELECT after_image_sha256, before_image_sha256, is_cut "
                "FROM grouping_boundary_history;"
            ).fetchall()
            pattern_rows = conn.execute(
                """
                SELECT after_shot_type, before_shot_type, is_cut,
                       SUM(confirmation_count) AS votes
                FROM grouping_boundary_history
                GROUP BY after_shot_type, before_shot_type, is_cut;
                """
            ).fetchall()
        exact = {
            (str(row["after_image_sha256"]), str(row["before_image_sha256"])): bool(row["is_cut"])
            for row in exact_rows
        }
        votes: dict[tuple[str, str], dict[bool, int]] = {}
        for row in pattern_rows:
            key = (str(row["after_shot_type"]), str(row["before_shot_type"]))
            votes.setdefault(key, {})[bool(row["is_cut"])] = int(row["votes"])
        decisions: dict[int, bool] = {}
        for index in range(len(hashes) - 1):
            exact_decision = exact.get((hashes[index], hashes[index + 1]))
            if exact_decision is not None:
                decisions[index] = exact_decision
                continue
            pattern_votes = votes.get((types[index], types[index + 1]), {})
            total = sum(pattern_votes.values())
            if total == 0:
                continue
            preferred, count = max(pattern_votes.items(), key=lambda item: item[1])
            if count > total / 2:
                decisions[index] = preferred
        return decisions

    def apply_rotation_correction(
        self,
        source_path: str | Path,
        *,
        output_path: str | Path | None = None,
        minimum_confidence: float = 0.88,
    ) -> Path:
        """Create an upright copy when cached rotation is confidently classified."""
        from PIL import Image

        source = Path(source_path)
        digest = self.sha256_file(source)
        result = self.get_classification(digest)
        if (
            result is None
            or int(result["rotation_degrees"]) not in {90, 180, 270}
            or float(result["rotation_confidence"]) < minimum_confidence
        ):
            return source
        destination = Path(output_path) if output_path is not None else source.with_name(
            f"{source.stem}_upright{source.suffix}"
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(source) as image:
            # PIL's positive angle rotates counter-clockwise; the model reports
            # the correction angle needed to make the subject upright.
            image.rotate(int(result["rotation_degrees"]), expand=True).save(destination)
        return destination


__all__ = ["GroupingCacheRepository", "VALID_SHOT_TYPES"]
