from __future__ import annotations

from pathlib import Path

import numpy as np

from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.visual_vector_repo import VisualVectorRepository


def test_visual_vectors_round_trip_as_normalized_float16(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "visual-vectors.sqlite3")
    try:
        repository = VisualVectorRepository(db)
        source = np.linspace(0.001, 1.0, 1_152, dtype=np.float32)
        source /= np.linalg.norm(source)

        assert repository.upsert_vectors({"thumbnail-sha256": source}, "siglip-test") == 1
        restored = repository.get_vectors(["thumbnail-sha256"], "siglip-test")

        assert set(restored) == {"thumbnail-sha256"}
        np.testing.assert_allclose(restored["thumbnail-sha256"], source, atol=5e-4)
        with db.read_connection() as connection:
            row = connection.execute(
                "SELECT dim, vector_blob FROM market_visual_vectors WHERE vector_key = ?;",
                ("thumbnail-sha256",),
            ).fetchone()
        assert row is not None
        assert int(row["dim"]) == 1_152
        assert len(bytes(row["vector_blob"])) == 1_152 * np.dtype(np.float16).itemsize
    finally:
        db.close()
