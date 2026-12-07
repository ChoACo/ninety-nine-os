"""SQLite persistence for compact, model-scoped float16 visual vectors."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import numpy as np

from nnos.domain.entities import kst_now_iso
from nnos.ledger.connection import LedgerDatabase


class VisualVectorRepository:
    """Store normalized image vectors as compact SQLite float16 blobs."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    def get_vectors(self, keys: Sequence[str], model_id: str) -> dict[str, np.ndarray]:
        """Batch-read vectors matching the exact keys and model version."""
        unique_keys = tuple(dict.fromkeys(str(key) for key in keys if str(key)))
        if not unique_keys:
            return {}
        found: dict[str, np.ndarray] = {}
        with self.db.read_connection() as conn:
            for offset in range(0, len(unique_keys), 900):
                batch = unique_keys[offset : offset + 900]
                placeholders = ",".join("?" for _key in batch)
                rows = conn.execute(
                    f"SELECT vector_key, dim, vector_blob FROM market_visual_vectors "
                    f"WHERE model_id = ? AND vector_key IN ({placeholders});",
                    (model_id, *batch),
                ).fetchall()
                for row in rows:
                    dim = int(row["dim"])
                    blob = bytes(row["vector_blob"])
                    expected_bytes = dim * np.dtype(np.float16).itemsize
                    if dim <= 0 or len(blob) != expected_bytes:
                        continue
                    vector = np.frombuffer(blob, dtype=np.float16).astype(np.float32)
                    norm = float(np.linalg.norm(vector))
                    if norm > 0:
                        vector /= norm
                    found[str(row["vector_key"])] = vector
        return found

    def upsert_vectors(
        self,
        entries: Mapping[str, np.ndarray] | Sequence[tuple[str, np.ndarray]],
        model_id: str,
    ) -> int:
        """Batch-upsert vectors after compacting each one to native float16 bytes."""
        pairs = entries.items() if isinstance(entries, Mapping) else entries
        now = kst_now_iso()
        rows: list[tuple[str, str, int, bytes, str]] = []
        for raw_key, raw_vector in pairs:
            key = str(raw_key).strip()
            vector = np.asarray(raw_vector, dtype=np.float32).reshape(-1)
            if not key or vector.size == 0 or not np.isfinite(vector).all():
                continue
            norm = float(np.linalg.norm(vector))
            if norm <= 0:
                continue
            normalized = (vector / norm).astype(np.float16)
            rows.append((key, model_id, int(normalized.size), normalized.tobytes(), now))
        if not rows:
            return 0
        with self.db.write_transaction() as conn:
            conn.executemany(
                """INSERT INTO market_visual_vectors
                   (vector_key, model_id, dim, vector_blob, created_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(vector_key) DO UPDATE SET
                       model_id = excluded.model_id,
                       dim = excluded.dim,
                       vector_blob = excluded.vector_blob,
                       created_at = excluded.created_at;""",
                rows,
            )
        return len(rows)


__all__ = ["VisualVectorRepository"]
