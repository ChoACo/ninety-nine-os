"""PR-53 regression tests: fine-grained batch progress steps and live heartbeat formatting."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

from nnos.channels.base import MutationOutcome
from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.registry import ChannelRegistry
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.bunjang_service import BunjangServiceMixin


class _StubBunjangService(BunjangServiceMixin):
    def __init__(self, db: LedgerDatabase, registry: ChannelRegistry) -> None:
        self.db = db
        self.channel_registry = registry


def _seed_bunjang_skus(db: LedgerDatabase, count: int) -> list[str]:
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    ids: list[str] = []
    for idx in range(count):
        sku = skus.create_sku(
            sku_code=f"NN-PR53-{idx:03d}",
            content_uid=f"uid-pr53-{idx:03d}",
            state=SkuState.ANALYZED,
            title=f"[M] STONE ISLAND 자켓 #{idx + 1}",
            brand="STONE ISLAND",
            category="자켓",
            gender_target=GenderTarget.MEN,
            size="M",
            base_list_price_krw=120_000,
            description="테스트용 스톤아일랜드 자켓 상세 설명입니다. 상태 양호합니다.",
        )
        listings.create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="main",
            remote_listing_id=str(458800000 + idx),
            listing_status=ListingStatus.ACTIVE,
            listed_price_krw=120_000,
        )
        ids.append(sku.sku_id)
    return ids


def test_proshop_edit_accepts_optional_progress_callback() -> None:
    sig = inspect.signature(BunjangAdapter.update_listings_in_proshop_edit_mode)
    assert "progress_callback" in sig.parameters
    assert sig.parameters["progress_callback"].default is None


def test_push_bunjang_updates_emits_granular_substeps_and_handles_legacy_adapter(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "nnos_pr53_push.sqlite3")
    sku_ids = _seed_bunjang_skus(db, 3)

    class _GranularAdapter(BunjangAdapter):
        def __init__(self) -> None:
            self._channel_code = ChannelCode.BUNJANG
            self._account_id = "main"

        def update_listings_in_proshop_edit_mode(  # type: ignore[override]
            self,
            items: Any,
            *,
            page_saved_callback: Any = None,
            progress_callback: Any = None,
        ) -> dict[str, MutationOutcome]:
            total_units = len(items) * 4
            if progress_callback is not None:
                progress_callback(0, total_units, "프로상점 편집모드 진입 중")
                for idx, item in enumerate(items, start=1):
                    progress_callback(idx * 2 - 1, total_units, f"번개 입력 중 · {item.sku.title}")
                    progress_callback(idx * 2, total_units, f"번개 입력 완료 · {item.sku.title}")
                progress_callback(len(items) * 3, total_units, "프로상점 페이지 저장·검증 중")
            outcomes = {
                item.sku.sku_id: MutationOutcome.verified_ok(
                    remote_listing_id=item.listing.remote_listing_id,
                    updated_price_krw=item.sku.base_list_price_krw,
                )
                for item in items
            }
            if page_saved_callback is not None:
                page_saved_callback(items, outcomes)
            return outcomes

    registry = ChannelRegistry()
    registry.register(_GranularAdapter())
    service = _StubBunjangService(db, registry)

    events: list[tuple[int, int, str]] = []
    result = service.push_bunjang_updates(
        sku_ids, progress_callback=lambda c, t, msg: events.append((c, t, msg))
    )

    assert result["applied_count"] == 3
    # 3 items * 4 steps = 12 fine-grained steps
    assert all(total == 12 for _cur, total, _msg in events)
    # Monotonically non-decreasing progress values
    currents = [cur for cur, _total, _msg in events]
    assert currents == sorted(currents)
    assert currents[-1] == 12
    # Must contain intermediate per-row steps before final commit
    assert any("번개 입력 중" in msg for _c, _t, msg in events)
    assert any("저장·검증 중" in msg for _c, _t, msg in events)

    # Legacy adapter without progress_callback parameter must still succeed
    class _LegacyAdapter(BunjangAdapter):
        def __init__(self) -> None:
            self._channel_code = ChannelCode.BUNJANG
            self._account_id = "main"

        def update_listings_in_proshop_edit_mode(  # type: ignore[override]
            self,
            items: Any,
            *,
            page_saved_callback: Any = None,
        ) -> dict[str, MutationOutcome]:
            outcomes = {
                item.sku.sku_id: MutationOutcome.verified_ok(
                    remote_listing_id=item.listing.remote_listing_id,
                    updated_price_krw=item.sku.base_list_price_krw,
                )
                for item in items
            }
            if page_saved_callback is not None:
                page_saved_callback(items, outcomes)
            return outcomes

    legacy_registry = ChannelRegistry()
    legacy_registry.register(_LegacyAdapter())
    legacy_service = _StubBunjangService(db, legacy_registry)
    legacy_events: list[tuple[int, int, str]] = []
    legacy_result = legacy_service.push_bunjang_updates(
        sku_ids, progress_callback=lambda c, t, msg: legacy_events.append((c, t, msg))
    )
    assert legacy_result["applied_count"] == 3
    assert legacy_events[-1][0] == legacy_events[-1][1] == 12


def test_set_bunjang_hidden_batch_emits_live_page_progress(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "nnos_pr53_hidden.sqlite3")
    sku_ids = _seed_bunjang_skus(db, 4)

    class _PagedHideAdapter(BunjangAdapter):
        def __init__(self) -> None:
            self._channel_code = ChannelCode.BUNJANG
            self._account_id = "main"

        def set_listings_hidden_batch(  # type: ignore[override]
            self,
            listings: Any,
            *,
            hidden: bool,
            page_callback: Any = None,
        ) -> dict[str, MutationOutcome]:
            all_outcomes: dict[str, MutationOutcome] = {}
            for offset in range(0, len(listings), 2):
                chunk = listings[offset : offset + 2]
                chunk_outcomes = {
                    listing.listing_id: MutationOutcome.verified_ok(
                        remote_listing_id=listing.remote_listing_id,
                    )
                    for listing in chunk
                }
                all_outcomes.update(chunk_outcomes)
                if page_callback is not None:
                    page_callback(chunk, chunk_outcomes)
            return all_outcomes

    registry = ChannelRegistry()
    registry.register(_PagedHideAdapter())
    service = _StubBunjangService(db, registry)

    events: list[tuple[int, int, str]] = []
    result = service.set_bunjang_hidden_batch(
        sku_ids,
        hidden=True,
        progress_callback=lambda c, t, msg: events.append((c, t, msg)),
    )

    assert result["changed_count"] == 4
    # Must emit intermediate progress after page 1 (2/4) before final completion
    assert any(cur == 2 and tot == 4 and "반영 중" in msg for cur, tot, msg in events)
