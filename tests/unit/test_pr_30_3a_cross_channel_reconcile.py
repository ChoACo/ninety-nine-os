from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    GenderTarget,
    ListingStatus,
)
from nnos.domain.sku_axes import ExceptionAlertFlag, compute_sku_four_axis_status
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.cross_channel_reconcile_service import (
    BunjangSoldBandAction,
    CrossChannelReconcileService,
)


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-3a-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "cross-channel-reconcile.sqlite3")
    yield db
    db.close()


def _create_bunjang_sold_sku(db: LedgerDatabase, suffix: str) -> str:
    sku = LedgerUnitOfWork(db).register_sku(
        sku_code=f"NN-PR303A-{suffix}",
        content_uid=f"pr303a-content-{suffix}",
        title=f"교차대조 상품 {suffix}",
        brand="테스트 브랜드",
        size="M",
        category="의류",
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=30_000,
    )
    with db.write_transaction() as conn:
        conn.execute(
            """
            UPDATE skus
            SET state = 'SOLD', sold_channel = 'bunjang',
                final_sold_price = 25_000, sold_at = '2026-12-12T10:00:00+09:00'
            WHERE sku_id = ?;
            """,
            (sku.sku_id,),
        )
    return sku.sku_id


def _add_band_listing(
    db: LedgerDatabase,
    sku_id: str,
    *,
    suffix: str,
    status: ListingStatus,
) -> str:
    listing = ListingRepository(db).create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        remote_listing_id=f"band-post-{suffix}",
        remote_url=f"https://band.us/band/post/{suffix}",
        listed_price_krw=30_000,
        listing_status=status,
    )
    return listing.listing_id


def _add_band_queue_job(db: LedgerDatabase, sku_id: str, listing_id: str) -> None:
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO outbox_jobs (
                job_id, idempotency_key, job_type, priority, sku_id, listing_id,
                channel_code, account_id, payload_json, status, available_at,
                created_at, updated_at
            ) VALUES (
                'job-pr303a', 'key-pr303a', 'PUBLISH', 100, ?, ?, 'band', 'default',
                '{}', 'PENDING', '2026-12-12T10:00:00+09:00',
                '2026-12-12T10:00:00+09:00', '2026-12-12T10:00:00+09:00'
            );
            """,
            (sku_id, listing_id),
        )


def _add_band_rotation_queue(db: LedgerDatabase, sku_id: str) -> None:
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO band_rotation_state (sku_id, rotation_status, updated_at)
            VALUES (?, ?, '2026-12-12T10:00:00+09:00');
            """,
            (sku_id, BandRotationStatus.SCHEDULED.value),
        )


def test_bunjang_sale_cancels_band_queue_and_rotation(ledger_db: LedgerDatabase) -> None:
    sku_id = _create_bunjang_sold_sku(ledger_db, "QUEUE")
    listing_id = _add_band_listing(
        ledger_db, sku_id, suffix="queue", status=ListingStatus.RESERVED
    )
    _add_band_queue_job(ledger_db, sku_id, listing_id)
    _add_band_rotation_queue(ledger_db, sku_id)

    result = CrossChannelReconcileService(ledger_db).reconcile_bunjang_sold_against_band()

    assert result.items[0].action is BunjangSoldBandAction.CANCELLED_QUEUE
    assert result.cancelled_queue_count == 3
    with ledger_db.read_connection() as conn:
        job = conn.execute("SELECT status FROM outbox_jobs WHERE sku_id = ?;", (sku_id,)).fetchone()
        listing = conn.execute(
            "SELECT listing_status FROM channel_listings WHERE listing_id = ?;", (listing_id,)
        ).fetchone()
        rotation = conn.execute(
            "SELECT rotation_status FROM band_rotation_state WHERE sku_id = ?;", (sku_id,)
        ).fetchone()
    assert job["status"] == "DEAD"
    assert listing["listing_status"] == ListingStatus.DELISTED.value
    assert rotation["rotation_status"] == BandRotationStatus.PAUSED.value


def test_zero_comment_band_post_is_deleted_only_after_callback_success(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_bunjang_sold_sku(ledger_db, "ZERO")
    listing_id = _add_band_listing(
        ledger_db, sku_id, suffix="zero", status=ListingStatus.ACTIVE
    )
    targets: list[str] = []
    result = CrossChannelReconcileService(ledger_db).reconcile_bunjang_sold_against_band(
        [sku_id],
        delete_band_post=lambda target: targets.append(target) or True,
        comment_count_lookup={listing_id: 0},
    )

    assert result.items[0].action is BunjangSoldBandAction.DELETED_ZERO_COMMENT_POST
    assert result.deleted_zero_comment_post_count == 1
    assert targets == ["https://band.us/band/post/zero"]
    with ledger_db.read_connection() as conn:
        row = conn.execute(
            "SELECT listing_status FROM channel_listings WHERE listing_id = ?;", (listing_id,)
        ).fetchone()
    assert row["listing_status"] == ListingStatus.DELISTED.value


@pytest.mark.parametrize("comment_count", [2, None])
def test_posts_with_comments_or_unknown_count_are_never_deleted_and_flagged(
    ledger_db: LedgerDatabase,
    comment_count: int | None,
) -> None:
    suffix = "COMMENTS" if comment_count is not None else "UNKNOWN"
    sku_id = _create_bunjang_sold_sku(ledger_db, suffix)
    listing_id = _add_band_listing(
        ledger_db, sku_id, suffix=suffix.casefold(), status=ListingStatus.ACTIVE
    )
    callback_calls: list[str] = []
    result = CrossChannelReconcileService(ledger_db).reconcile_bunjang_sold_against_band(
        [sku_id],
        delete_band_post=lambda target: callback_calls.append(target) or True,
        comment_count_lookup={listing_id: comment_count},
    )

    assert result.items[0].action is BunjangSoldBandAction.FLAGGED_DOUBLE_SALE_WARNING
    assert callback_calls == []
    sku = LedgerUnitOfWork(ledger_db).get_sku(sku_id)
    assert sku.attributes["double_sale_warning"] is True
    assert sku.attributes["double_sale_warning_label"] == "⚠️ 경고: 이중판매"
    assert sku.attributes["double_sale_comment_count"] == comment_count
    status = compute_sku_four_axis_status(sku)
    assert ExceptionAlertFlag.DOUBLE_SALE_RISK in status.exception_flags
    with ledger_db.read_connection() as conn:
        listing = conn.execute(
            "SELECT listing_status FROM channel_listings WHERE listing_id = ?;", (listing_id,)
        ).fetchone()
        event = conn.execute(
            """
            SELECT event_type FROM sku_events
            WHERE sku_id = ? AND event_type = 'DOUBLE_SALE_WARNING_FLAGGED';
            """,
            (sku_id,),
        ).fetchone()
    assert listing["listing_status"] == ListingStatus.ACTIVE.value
    assert event is not None


def test_reconcile_tab_warning_filter_and_hud_views_have_no_raw_sql(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_bunjang_sold_sku(ledger_db, "HUD-WARNING")
    listing_id = _add_band_listing(
        ledger_db, sku_id, suffix="hud-warning", status=ListingStatus.ACTIVE
    )
    CrossChannelReconcileService(ledger_db).reconcile_bunjang_sold_against_band(
        [sku_id], comment_count_lookup={listing_id: 1}
    )

    view = InventoryMatrixView(ledger_db)
    try:
        task = view._task
        if task is not None and task.isRunning():
            task.wait()
        view.session_tabs.setCurrentIndex(3)
        assert view.sold_reconcile_filter_buttons["DOUBLE_SALE_WARNING"].text() == (
            "⚠️ 경고: 이중판매 (1)"
        )
        view.sold_reconcile_filter_buttons["DOUBLE_SALE_WARNING"].click()
        assert view.sold_reconcile_table.rowCount() == 1
        assert view.sold_reconcile_table.item(0, 8).text() == "⚠️ 경고: 이중판매"

        hud_paths = (
            Path(__file__).parents[2]
            / "src"
            / "nnos"
            / "hud"
            / "views"
            / "inventory_matrix_view.py",
            Path(__file__).parents[2]
            / "src"
            / "nnos"
            / "hud"
            / "views"
            / "inventory_matrix_reconcile_tab.py",
        )
        sql_tokens = re.compile(
            r"\b(?:SELECT\s+.+?\s+FROM|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b",
            re.I | re.S,
        )
        for path in hud_paths:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            string_literals = [
                node.value
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            ]
            assert not any(sql_tokens.search(value) for value in string_literals), path
    finally:
        view.close()
    _ = qapp
