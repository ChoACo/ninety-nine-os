"""Unit tests for PR-111: Fix pickup/toggle HTTP 502 & remove Damine Band slot2."""

from __future__ import annotations

from pathlib import Path

from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mobile_pickup_repo import set_pickup_mark


def test_real_ledger_database_supports_write_connection_for_pickup_toggle(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "nnos.sqlite3")
    try:
        res1 = set_pickup_mark(
            db,
            channel_code="bunjang",
            item_key="458809457",
            picked_up=True,
        )
        assert res1["picked_up"] is True
        assert res1["channel_code"] == "bunjang"
        assert res1["item_key"] == "458809457"

        res2 = set_pickup_mark(
            db,
            channel_code="bunjang",
            item_key="458809457",
            picked_up=False,
        )
        assert res2["picked_up"] is False

        with db.read_connection() as conn:
            row = conn.execute(
                "SELECT picked_up FROM mobile_pickup_marks WHERE channel_code=? AND item_key=?;",
                ("bunjang", "458809457"),
            ).fetchone()
            assert row is not None
            assert int(row["picked_up"]) == 0
    finally:
        db.close()
