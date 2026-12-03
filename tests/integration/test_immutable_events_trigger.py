from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from nnos.domain.enums import SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def test_sku_events_reject_update_and_delete_at_database_trigger_level(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "immutable.sqlite3"
    with LedgerDatabase(db_file) as db:
        uow = LedgerUnitOfWork(db)
        sku = uow.register_sku(
            sku_code="NN-IMM-0001",
            content_uid="uid_immutable_0001",
            actor="intake_test",
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.PHOTOGRAPHED,
            event_type="MEDIA_LINKED",
            actor="intake_test",
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.ANALYZED,
            event_type="SKU_ANALYZED",
            actor="intake_test",
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.LISTED,
            event_type="SKU_LISTED",
            actor="intake_test",
        )

        before_events = uow.list_events(sku.sku_id)
        assert len(before_events) == 4

        # Attempt direct SQL UPDATE on sku_events -> must be aborted by trigger
        with pytest.raises(
            sqlite3.DatabaseError, match="sku_events table is append-only immutable"
        ):
            with db.write_transaction() as conn:
                conn.execute(
                    "UPDATE sku_events SET actor = 'tampered' WHERE sku_id = ?;",
                    (sku.sku_id,),
                )

        # Attempt direct SQL DELETE on sku_events -> must be aborted by trigger
        with pytest.raises(
            sqlite3.DatabaseError, match="sku_events table is append-only immutable"
        ):
            with db.write_transaction() as conn:
                conn.execute(
                    "DELETE FROM sku_events WHERE sku_id = ?;",
                    (sku.sku_id,),
                )

        # Verify original event log is 100% untouched
        after_events = uow.list_events(sku.sku_id)
        assert after_events == before_events
