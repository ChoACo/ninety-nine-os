from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMessageBox

from nnos.bootstrap import NnosRuntime
from nnos.channels.base import MutationOutcome, SoldSignal
from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.registry import ChannelRegistry
from nnos.domain.entities import KST, ChannelListing
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hud.app import MissionControlWindow
from nnos.hud.views.dashboard_view import DashboardView
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.orchestrator.cross_channel_lock import CrossChannelLock


class _OpsAdapter(BunjangAdapter):
    def __init__(self) -> None:
        super().__init__(transport=cast(Any, object()))
        self.signals: tuple[SoldSignal, ...] = ()
        self.prices: list[tuple[str, int]] = []
        self.hidden: list[str] = []
        self.received_targets: tuple[ChannelListing, ...] = ()

    def sync_sold(
        self, active_listings: Sequence[ChannelListing] = ()
    ) -> tuple[SoldSignal, ...]:
        self.received_targets = tuple(active_listings)
        self._last_sync_sold_stats = {"scanned_pages": 3, "scanned_rows": 17}
        return self.signals

    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        self.prices.append((listing.listing_id, new_price_krw))
        return MutationOutcome.verified_ok(
            remote_listing_id=listing.remote_listing_id,
            updated_price_krw=new_price_krw,
        )

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        self.hidden.append(listing.listing_id)
        return MutationOutcome.verified_ok(remote_listing_id=listing.remote_listing_id)

    def set_listings_hidden_batch(
        self,
        listings: Sequence[ChannelListing],
        *,
        hidden: bool,
        page_callback: Any = None,
    ) -> dict[str, MutationOutcome]:
        _ = hidden
        outcomes = {
            listing.listing_id: self.delist(listing, reason="test batch") for listing in listings
        }
        if page_callback is not None:
            override = page_callback(listings, outcomes)
            if override is not None:
                outcomes.update(override)
        return outcomes


def _runtime(db: LedgerDatabase, uow: LedgerUnitOfWork, adapter: _OpsAdapter) -> NnosRuntime:
    registry = ChannelRegistry()
    registry.register(adapter)
    return NnosRuntime(
        storage=cast(Any, None),
        db=db,
        unit_of_work=uow,
        budget_governor=cast(Any, None),
        gpu_worker=cast(Any, None),
        sleep_guard=cast(Any, None),
        channel_registry=registry,
        cross_channel_lock=CrossChannelLock(uow),
        outbox_dispatcher=cast(Any, None),
        storage_lifecycle=cast(Any, None),
        catchup_scheduler=cast(Any, None),
        intake_pipeline=cast(Any, None),
        openrouter_client=None,
    )


def _active_sku(
    uow: LedgerUnitOfWork,
    *,
    suffix: str,
    price: int = 25_000,
    age_days: int = 0,
) -> tuple[str, ChannelListing]:
    sku = uow.register_sku(
        sku_code=f"NN-PR54-{suffix}",
        content_uid=f"uid-pr54-{suffix}",
        title=f"상품 {suffix}",
        sourcing_cost_krw=5_000,
        base_list_price_krw=price,
    )
    for state in (SkuState.PHOTOGRAPHED, SkuState.ANALYZED, SkuState.LISTED):
        uow.transition_sku_state(
            sku.sku_id,
            state,
            event_type=f"TEST_{state.value}",
            actor="test",
        )
    anchor = (datetime.now(KST) - timedelta(days=age_days)).isoformat()
    with uow.db.write_transaction() as conn:
        conn.execute(
            "UPDATE skus SET first_listed_at = ? WHERE sku_id = ?;",
            (anchor, sku.sku_id),
        )
    listing = uow.upsert_channel_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id=f"remote-{suffix}",
        listed_price_krw=price,
        listing_status=ListingStatus.ACTIVE,
    )
    return sku.sku_id, listing


def test_runtime_bunjang_sync_scans_all_pages_and_skips_external_sale(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "sold-sync.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        adapter = _OpsAdapter()
        sku_id, listing = _active_sku(uow, suffix="sold")
        adapter.signals = (
            SoldSignal(
                channel_code=ChannelCode.BUNJANG,
                account_id="default",
                remote_listing_id=listing.remote_listing_id or "",
                final_sold_price_krw=23_000,
                raw_metadata={"title": "상품 sold"},
            ),
            SoldSignal(
                channel_code=ChannelCode.BUNJANG,
                account_id="default",
                remote_listing_id="external-only",
                final_sold_price_krw=11_000,
                raw_metadata={"title": "원장 외부 상품"},
            ),
        )
        runtime = _runtime(db, uow, adapter)

        result = runtime.run_bunjang_sync_sold()

        sold = SkuRepository(db).get_sku(sku_id)
        assert result == {
            "scanned_pages": 3,
            "scanned_rows": 17,
            "newly_sold_count": 1,
            "newly_sold_titles": ["상품 sold"],
        }
        assert sold is not None
        assert sold.state == SkuState.SOLD
        assert sold.final_sold_price == 23_000
        assert tuple(item.listing_id for item in adapter.received_targets) == (
            listing.listing_id,
        )


def test_runtime_bunjang_markdown_preview_and_apply_preserve_cumulative_policy(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from nnos import bootstrap

    now = datetime(2026, 12, 4, 12, tzinfo=KST)
    monkeypatch.setattr(bootstrap, "kst_now", lambda: now)
    with LedgerDatabase(tmp_path / "markdown.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        adapter = _OpsAdapter()
        day3_sku, day3_listing = _active_sku(
            uow, suffix="day3", price=25_000, age_days=3
        )
        day6_sku, day6_listing = _active_sku(
            uow, suffix="day6", price=30_000, age_days=6
        )
        with db.write_transaction() as conn:
            conn.executemany(
                "UPDATE skus SET first_listed_at = ? WHERE sku_id = ?;",
                (
                    ((now - timedelta(days=3)).isoformat(), day3_sku),
                    ((now - timedelta(days=6)).isoformat(), day6_sku),
                ),
            )
        runtime = _runtime(db, uow, adapter)

        preview = runtime.preview_bunjang_markdowns()
        by_sku = {str(item["sku_id"]): item for item in preview}
        assert by_sku[day3_sku]["target_price_krw"] == 23_000
        assert by_sku[day3_sku]["markdown_amount_krw"] == 2_000
        assert by_sku[day6_sku]["target_price_krw"] == 25_000
        assert by_sku[day6_sku]["markdown_amount_krw"] == 5_000

        applied = runtime.apply_bunjang_markdowns([day3_sku])
        assert applied["applied_count"] == 1
        assert adapter.prices == [(day3_listing.listing_id, 23_000)]
        assert ListingRepository(db).get_listing(day3_listing.listing_id).listed_price_krw == 23_000  # type: ignore[union-attr]
        day3_after = SkuRepository(db).get_sku(day3_sku)
        assert day3_after is not None
        assert day3_after.base_list_price_krw == 23_000

        # The next policy step remains 5,000 below the original price, i.e. an
        # additional 3,000 below the D+3 value after the DB base price was updated.
        with db.write_transaction() as conn:
            conn.execute(
                "UPDATE skus SET first_listed_at = ? WHERE sku_id = ?;",
                ((now - timedelta(days=6)).isoformat(), day3_sku),
            )
        next_step = runtime.preview_bunjang_markdowns()
        day3_again = next(item for item in next_step if item["sku_id"] == day3_sku)
        assert day3_again["target_price_krw"] == 20_000
        assert runtime.apply_bunjang_markdowns([day3_sku])["applied_count"] == 1
        assert adapter.prices[-1] == (day3_listing.listing_id, 20_000)
        assert ListingRepository(db).get_listing(day6_listing.listing_id).listed_price_krw == 30_000  # type: ignore[union-attr]


def test_high_end_off_season_markdown_is_deferred_until_season_arrives(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from nnos import bootstrap

    current = datetime(2026, 12, 4, 12, tzinfo=KST)
    monkeypatch.setattr(bootstrap, "kst_now", lambda: current)
    with LedgerDatabase(tmp_path / "deferred-markdown.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        sku_id, _listing = _active_sku(
            uow, suffix="summer-high-end", price=60_000, age_days=6
        )
        repository = SkuRepository(db)
        sku = repository.get_sku(sku_id)
        assert sku is not None
        repository.update_sku(
            sku_id,
            expected_lock_version=sku.lock_version,
            attributes={
                "market_tier": "HIGH_END",
                "garment_season": "SUMMER",
                "defer_markdown_until_season": True,
            },
        )
        runtime = _runtime(db, uow, _OpsAdapter())

        assert runtime.preview_bunjang_markdowns() == []

        current = datetime(2027, 6, 4, 12, tzinfo=KST)
        in_season = runtime.preview_bunjang_markdowns()
        assert [item["sku_id"] for item in in_season] == [sku_id]


def test_runtime_bunjang_markdowns_clamp_at_15000_and_skip_floor_price(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from nnos import bootstrap

    now = datetime(2026, 12, 4, 12, tzinfo=KST)
    monkeypatch.setattr(bootstrap, "kst_now", lambda: now)
    with LedgerDatabase(tmp_path / "markdown-floor.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        adapter = _OpsAdapter()
        clamp_id, clamp_listing = _active_sku(
            uow, suffix="floor-clamp", price=16_000, age_days=3
        )
        floor_id, floor_listing = _active_sku(
            uow, suffix="already-at-floor", price=15_000, age_days=3
        )
        with db.write_transaction() as conn:
            conn.executemany(
                "UPDATE skus SET first_listed_at = ? WHERE sku_id = ?;",
                (
                    ((now - timedelta(days=3)).isoformat(), clamp_id),
                    ((now - timedelta(days=3)).isoformat(), floor_id),
                ),
            )
        runtime = _runtime(db, uow, adapter)

        candidates = runtime.preview_bunjang_markdowns()
        assert [(item["sku_id"], item["target_price_krw"]) for item in candidates] == [
            (clamp_id, 15_000)
        ]
        result = runtime.apply_bunjang_markdowns()

        assert result["applied_sku_ids"] == [clamp_id]
        assert adapter.prices == [(clamp_listing.listing_id, 15_000)]
        clamped_listing = ListingRepository(db).get_listing(clamp_listing.listing_id)
        unchanged_listing = ListingRepository(db).get_listing(floor_listing.listing_id)
        assert clamped_listing is not None and clamped_listing.listed_price_krw == 15_000
        assert unchanged_listing is not None and unchanged_listing.listed_price_krw == 15_000


def test_markdown_uses_remote_registered_date_and_skips_modified_today(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from nnos import bootstrap

    now = datetime(2026, 12, 4, 12, tzinfo=KST)
    monkeypatch.setattr(bootstrap, "kst_now", lambda: now)
    with LedgerDatabase(tmp_path / "remote-markdown-date.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        adapter = _OpsAdapter()
        remote_anchor_sku, remote_anchor_listing = _active_sku(
            uow, suffix="remote-anchor", price=25_000, age_days=1
        )
        modified_today_sku, modified_today_listing = _active_sku(
            uow, suffix="modified-today", price=30_000, age_days=10
        )
        listings = ListingRepository(db)
        listings.update_listing(
            remote_anchor_listing.listing_id,
            channel_payload={
                "bunjang_registered_at": "2026-12-01",
                "bunjang_modified_at": "2026-12-02",
            },
        )
        listings.update_listing(
            modified_today_listing.listing_id,
            channel_payload={
                "bunjang_registered_at": "2026-11-28",
                "bunjang_modified_at": now.date().isoformat(),
            },
        )
        runtime = _runtime(db, uow, adapter)

        preview = runtime.preview_bunjang_markdowns()

        assert [item["sku_id"] for item in preview] == [remote_anchor_sku]
        assert preview[0]["age_days"] == 3
        assert preview[0]["target_price_krw"] == 23_000
        assert modified_today_sku not in {item["sku_id"] for item in preview}


def test_runtime_hide_calls_only_bunjang_delist_and_keeps_other_channels_active(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "hide.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        adapter = _OpsAdapter()
        sku_id, listing = _active_sku(uow, suffix="hide")
        fruits_listing = uow.upsert_channel_listing(
            sku_id=sku_id,
            channel_code=ChannelCode.FRUITS,
            account_id="default",
            remote_listing_id="fruit-still-active",
            listed_price_krw=25_000,
            listing_status=ListingStatus.ACTIVE,
        )
        runtime = _runtime(db, uow, adapter)

        result = runtime.hide_bunjang_skus([sku_id])

        assert result["hidden_count"] == 1
        assert adapter.hidden == [listing.listing_id]
        assert adapter.prices == []
        bunjang_after = ListingRepository(db).get_listing(listing.listing_id)
        fruits_after = ListingRepository(db).get_listing(fruits_listing.listing_id)
        assert bunjang_after is not None
        assert bunjang_after.listing_status == ListingStatus.DELISTED
        assert fruits_after is not None
        assert fruits_after.listing_status == ListingStatus.ACTIVE


def test_dashboard_emits_bunjang_actions(qapp: object) -> None:
    dashboard = DashboardView()
    sync_calls: list[bool] = []
    markdown_calls: list[bool] = []
    dashboard.bunjang_sync_sold_requested.connect(lambda: sync_calls.append(True))
    dashboard.bunjang_markdowns_requested.connect(lambda: markdown_calls.append(True))

    QTest.mouseClick(dashboard.bunjang_sync_sold_button, Qt.MouseButton.LeftButton)
    QTest.mouseClick(dashboard.bunjang_markdowns_button, Qt.MouseButton.LeftButton)

    assert sync_calls == [True]
    assert markdown_calls == [True]
    dashboard.close()
    _ = qapp


def test_dashboard_markdown_confirmation_cancel_does_not_apply(
    monkeypatch: Any,
) -> None:
    calls: list[list[str]] = []
    messages: list[str] = []
    runtime = SimpleNamespace(
        apply_bunjang_markdowns=lambda sku_ids: calls.append(sku_ids)
    )
    window = SimpleNamespace(
        _runtime=runtime,
        _show_error=messages.append,
    )
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.No,
    )

    MissionControlWindow._confirm_bunjang_markdowns(
        window,  # type: ignore[arg-type]
        [
            {
                "sku_id": "sku-approved-preview",
                "title": "나이키 맨투맨",
                "current_price_krw": 25_000,
                "target_price_krw": 23_000,
                "markdown_after_days": 3,
                "age_days": 4,
            }
        ],
    )

    assert calls == []
    assert messages == ["번개장터 가격인하를 취소했습니다."]


def test_workspace_hide_confirmation_cancel_does_not_execute_command(
    qapp: object, ledger_db: object, monkeypatch: Any
) -> None:
    uow = LedgerUnitOfWork(ledger_db)  # type: ignore[arg-type]
    sku_id, _listing = _active_sku(uow, suffix="cancel-hide")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.No,
    )
    workspace = StudioWorkspace(
        ledger_db,
        hide_bunjang_command=lambda ids: calls.append(ids),  # type: ignore[arg-type]
    )
    workspace.state_filter.setCurrentIndex(workspace.state_filter.findData("LISTED_ACTIVE"))
    for row in range(workspace.inventory_list.count()):
        item = workspace.inventory_list.item(row)
        if item is not None and item.data(Qt.ItemDataRole.UserRole) == sku_id:
            workspace.inventory_list.setCurrentItem(item)
            break

    workspace._hide_bunjang_selected()

    assert calls == []
    workspace.close()
    _ = qapp


def test_runtime_bunjang_sync_snapshots_realized_sale_outcome(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "sold-outcome-sync.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        adapter = _OpsAdapter()
        sku_id, listing = _active_sku(uow, suffix="outcome-sync")
        adapter.signals = (
            SoldSignal(
                channel_code=ChannelCode.BUNJANG,
                account_id="default",
                remote_listing_id=listing.remote_listing_id or "",
                final_sold_price_krw=23_000,
                detected_at="2026-11-30T10:00:00+09:00",
                raw_metadata={
                    "title": "상품 outcome-sync",
                    "registered_at": "2026-11-20",
                    "views": 87,
                    "likes": 5,
                },
            ),
        )
        runtime = _runtime(db, uow, adapter)

        result = runtime.run_bunjang_sync_sold()

        outcomes = SaleOutcomeRepository(db).list_sale_outcomes()
        assert result["newly_sold_count"] == 1
        assert len(outcomes) == 1
        outcome = outcomes[0]
        assert outcome.sku_id == sku_id
        assert outcome.source == "BUNJANG_SYNC"
        assert outcome.channel_code == "BUNJANG"
        assert outcome.initial_list_price_krw == 25_000
        assert outcome.final_sold_price_krw == 23_000
        assert outcome.days_to_sell == 10
        assert outcome.views_at_sale == 87
        assert outcome.likes_at_sale == 5


def test_manual_sale_outcome_marks_sold_and_allows_post_sale_correction(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "manual-sale-outcome.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        adapter = _OpsAdapter()
        sku_id, _listing = _active_sku(uow, suffix="manual-outcome")
        runtime = _runtime(db, uow, adapter)

        first = runtime.record_manual_sale_outcome(
            sku_id,
            28_000,
            "DIRECT_CHAT",
            "채팅 네고 1차",
        )

        sold = SkuRepository(db).get_sku(sku_id)
        assert sold is not None
        assert sold.state == SkuState.SOLD
        assert sold.final_sold_price == 28_000
        assert sold.sold_channel == ChannelCode.BUNJANG
        assert first.source == "MANUAL_CONFIRM"
        assert first.channel_code == "DIRECT_CHAT"
        assert first.initial_list_price_krw == 25_000
        assert first.final_sold_price_krw == 28_000
        assert first.notes == "채팅 네고 1차"
        first_sold_at = first.sold_at
        first_outcome_id = first.outcome_id

        corrected = runtime.record_manual_sale_outcome(
            sku_id,
            26_000,
            "KARROT",
            "사후 네고가 수정",
        )

        corrected_sku = SkuRepository(db).get_sku(sku_id)
        outcomes = SaleOutcomeRepository(db).list_sale_outcomes()
        assert corrected_sku is not None
        assert corrected_sku.state == SkuState.SOLD
        assert corrected_sku.final_sold_price == 26_000
        assert len(outcomes) == 1
        assert corrected.outcome_id == first_outcome_id
        assert corrected.final_sold_price_krw == 26_000
        assert corrected.channel_code == "KARROT"
        assert corrected.notes == "사후 네고가 수정"
        assert corrected.initial_list_price_krw == 25_000
        assert corrected.sold_at == first_sold_at


@pytest.mark.parametrize(
    "initial_state,progression",
    [
        (SkuState.SOURCED, ()),
        (SkuState.PHOTOGRAPHED, (SkuState.PHOTOGRAPHED,)),
        (SkuState.ANALYZED, (SkuState.PHOTOGRAPHED, SkuState.ANALYZED)),
        (
            SkuState.LISTED,
            (SkuState.PHOTOGRAPHED, SkuState.ANALYZED, SkuState.LISTED),
        ),
        (
            SkuState.ROTATING,
            (
                SkuState.PHOTOGRAPHED,
                SkuState.ANALYZED,
                SkuState.LISTED,
                SkuState.ROTATING,
            ),
        ),
    ],
)
def test_manual_sale_outcome_advances_pre_listing_states_legally(
    tmp_path: Path,
    initial_state: SkuState,
    progression: tuple[SkuState, ...],
) -> None:
    with LedgerDatabase(tmp_path / f"manual-sale-{initial_state.value}.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        sku = uow.register_sku(
            sku_code=f"NN-MANUAL-{initial_state.value}",
            content_uid=f"manual-{initial_state.value}",
            title="수동 판매 확정 테스트 상품",
            sourcing_cost_krw=5_000,
            base_list_price_krw=25_000,
        )
        for state in progression:
            uow.transition_sku_state(
                sku.sku_id,
                state,
                event_type=f"TEST_{state.value}",
                actor="test",
            )
        runtime = _runtime(db, uow, _OpsAdapter())

        outcome = runtime.record_manual_sale_outcome(
            sku.sku_id, 21_000, "DIRECT_CHAT", "현장 직거래"
        )

        sold = SkuRepository(db).get_sku(sku.sku_id)
        outcomes = SaleOutcomeRepository(db).list_sale_outcomes()
        assert sold is not None
        assert sold.state == SkuState.SOLD
        assert sold.final_sold_price == 21_000
        assert len(outcomes) == 1
        assert outcomes[0] == outcome
        assert outcome.source == "MANUAL_CONFIRM"
        assert outcome.channel_code == "DIRECT_CHAT"
        assert outcome.final_sold_price_krw == 21_000
