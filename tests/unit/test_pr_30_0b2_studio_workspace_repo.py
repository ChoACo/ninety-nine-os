"""PR-30.0B2: Studio workspace repository ownership and raw-SQL guard."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from nnos.domain.enums import (
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    ShotType,
    SkuState,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.errors import InventoryAlreadyLockedError
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.studio_workspace_repo import StudioWorkspaceRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork

_REPO_ROOT = Path(__file__).resolve().parents[2]
_VIEWS_DIR = _REPO_ROOT / "src/nnos/hud/views"
_VIEW_SOURCES = tuple(sorted(_VIEWS_DIR.glob("*.py")))


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "pr-30-0b2.sqlite3")
    yield db
    db.close()


def _create_sku(
    ledger_db: LedgerDatabase,
    suffix: str,
    *,
    state: SkuState = SkuState.ANALYZED,
    attributes: dict[str, object] | None = None,
) -> str:
    uow = LedgerUnitOfWork(ledger_db)
    sku = uow.register_sku(
        sku_code=f"NN-PR300B2-{suffix}",
        content_uid=f"pr-300-0b2-content-{suffix}",
        title=f"PR30B2 상품 {suffix}",
        brand="테스트브랜드",
        size="M",
        category="자켓",
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=30_000,
        band_list_price_krw=12_000,
    )
    for next_state in (
        SkuState.PHOTOGRAPHED,
        SkuState.ANALYZED,
        SkuState.LISTED,
        SkuState.ROTATING,
    ):
        if sku.state == state:
            break
        uow.transition_sku_state(
            sku.sku_id,
            next_state,
            event_type=f"TEST_{next_state.value}",
            actor="pr30_test",
        )
        sku = uow.get_sku(sku.sku_id)
        if next_state == state:
            break
    if state == SkuState.SOLD:
        from nnos.domain.entities import SoldTransitionCommand

        uow.record_sold_and_lock_channels(
            SoldTransitionCommand(
                sku_id=sku.sku_id,
                sold_channel=ChannelCode.BAND,
                final_sold_price=12_000,
                actor="pr30_test",
            )
        )
    if state == SkuState.LIQUIDATED:
        from nnos.domain.entities import LiquidateTransitionCommand

        uow.liquidate_sku_and_delist_all(
            LiquidateTransitionCommand(
                sku_id=sku.sku_id,
                actor="pr30_test",
                reason="fixture",
            )
        )
    if attributes is not None:
        current = SkuRepository(ledger_db).get_sku(sku.sku_id)
        assert current is not None
        SkuRepository(ledger_db).update_sku(
            sku.sku_id,
            expected_lock_version=current.lock_version,
            attributes={**current.attributes, **attributes},
        )
    return sku.sku_id


def _add_listing(
    ledger_db: LedgerDatabase,
    sku_id: str,
    *,
    remote_listing_id: str,
    status: ListingStatus = ListingStatus.ACTIVE,
    channel: ChannelCode = ChannelCode.BUNJANG,
) -> str:
    listing = ListingRepository(ledger_db).create_listing(
        sku_id=sku_id,
        channel_code=channel,
        remote_listing_id=remote_listing_id,
        listed_price_krw=25_000,
        listing_status=status,
    )
    return listing.listing_id


def _add_media(
    ledger_db: LedgerDatabase,
    sku_id: str,
    tmp_path: Path,
    name: str,
    *,
    sort_order: int,
    media_role: MediaRole = MediaRole.ORIGINAL,
    captured_at: str | None = None,
) -> str:
    path = tmp_path / f"{name}.jpg"
    path.write_bytes(f"photo-{name}".encode())
    media = SkuRepository(ledger_db).add_media(
        sku_id=sku_id,
        original_path=str(path),
        original_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        shot_type=ShotType.FRONT,
        media_role=media_role,
        sort_order=sort_order,
        is_primary=sort_order == 0,
        captured_at=captured_at,
    )
    return media.media_id


def _insert_reconcile_outbox(ledger_db: LedgerDatabase, sku_id: str) -> None:
    with ledger_db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO outbox_jobs (
                job_id, idempotency_key, job_type, priority, sku_id,
                channel_code, account_id, payload_json, status, attempt_count,
                available_at, last_error, created_at, updated_at
            ) VALUES (
                ?, ?, 'PUBLISH', 10, ?, 'bunjang', 'default', '{}',
                'RECONCILE_REQUIRED', 0, '2026-12-13T10:00:00+09:00', '',
                '2026-12-13T10:00:00+09:00', '2026-12-13T10:00:00+09:00'
            );
            """,
            (f"job-{sku_id}", f"idem-{sku_id}", sku_id),
        )


def test_workspace_filters_and_badge_reads_preserve_legacy_queries(
    ledger_db: LedgerDatabase,
) -> None:
    draft_id = _create_sku(ledger_db, "DRAFT", state=SkuState.PHOTOGRAPHED)
    listed_active_id = _create_sku(ledger_db, "LISTED-ACTIVE", state=SkuState.LISTED)
    _add_listing(
        ledger_db,
        listed_active_id,
        remote_listing_id="pid-listed-active",
    )
    listed_unlinked_id = _create_sku(
        ledger_db, "LISTED-UNLINKED", state=SkuState.LISTED
    )
    dirty_id = _create_sku(
        ledger_db,
        "DIRTY",
        state=SkuState.ANALYZED,
        attributes={"bunjang_sync_dirty": True},
    )
    _add_listing(ledger_db, dirty_id, remote_listing_id="pid-dirty")
    reconcile_id = _create_sku(ledger_db, "RECONCILE", state=SkuState.ANALYZED)
    _add_listing(
        ledger_db,
        reconcile_id,
        remote_listing_id="pid-reconcile",
        status=ListingStatus.RECONCILE_REQUIRED,
    )
    outbox_hold_id = _create_sku(ledger_db, "OUTBOX-HOLD", state=SkuState.PHOTOGRAPHED)
    _insert_reconcile_outbox(ledger_db, outbox_hold_id)
    sold_id = _create_sku(ledger_db, "SOLD", state=SkuState.SOLD)
    liquidated_id = _create_sku(ledger_db, "LIQUIDATED", state=SkuState.LIQUIDATED)

    repository = StudioWorkspaceRepository(ledger_db)

    assert {
        sku.sku_id for sku in repository.list_workspace_skus("UNLISTED")
    } == {draft_id, reconcile_id, outbox_hold_id}
    empty_snapshot = repository.load_workspace("")
    assert {sku.sku_id for sku in empty_snapshot.skus} == {
        draft_id,
        reconcile_id,
        outbox_hold_id,
    }
    assert empty_snapshot.reconcile_channels == {
        reconcile_id: ("bunjang",),
        outbox_hold_id: ("bunjang",),
    }
    assert empty_snapshot.linked_bunjang_sku_ids == {
        listed_active_id,
        dirty_id,
        reconcile_id,
    }

    assert {
        sku.sku_id for sku in repository.list_workspace_skus("SYNCED_ACTIVE")
    } == {listed_active_id, dirty_id, reconcile_id}
    assert {
        sku.sku_id for sku in repository.list_workspace_skus("BUNJANG_DIRTY")
    } == {dirty_id}
    assert {
        sku.sku_id for sku in repository.list_workspace_skus("LISTED_ACTIVE")
    } == {listed_active_id, listed_unlinked_id, dirty_id}
    active_ids = {
        sku.sku_id for sku in repository.list_workspace_skus("ACTIVE")
    }
    assert active_ids == {
        draft_id,
        listed_active_id,
        listed_unlinked_id,
        dirty_id,
        reconcile_id,
        outbox_hold_id,
    }
    assert sold_id not in active_ids
    assert liquidated_id not in active_ids
    assert {
        sku.sku_id for sku in repository.list_workspace_skus("PHOTOGRAPHED")
    } == {draft_id, outbox_hold_id}
    assert {
        sku.sku_id for sku in repository.list_workspace_skus(SkuState.LIQUIDATED.value)
    } == {liquidated_id}

    assert repository.sku_has_listing(listed_active_id) is True
    assert repository.sku_has_listing(draft_id) is False
    assert repository.has_linked_bunjang_listing(dirty_id) is True
    assert repository.has_linked_bunjang_listing(listed_unlinked_id) is False
    assert repository.count_active_bunjang_listings(
        [listed_active_id, dirty_id, listed_unlinked_id, "missing"]
    ) == 2
    assert repository.count_active_bunjang_listings([]) == 0
    assert set(repository.list_unlisted_sku_ids()) == {
        draft_id,
        reconcile_id,
        outbox_hold_id,
    }
    assert repository.list_unlisted_sku_ids() == sorted(
        [draft_id, reconcile_id, outbox_hold_id]
    )
    assert set(repository.list_linked_bunjang_sku_ids()) == {
        listed_active_id,
        dirty_id,
        reconcile_id,
    }
    assert repository.list_reconcile_channels() == {
        reconcile_id: ("bunjang",),
        outbox_hold_id: ("bunjang",),
    }


def test_latest_bunjang_remote_listing_id_uses_updated_at_order(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(ledger_db, "LATEST-PID", state=SkuState.LISTED)
    older_listing_id = _add_listing(
        ledger_db, sku_id, remote_listing_id="pid-older"
    )
    newer_listing_id = _add_listing(
        ledger_db,
        sku_id,
        remote_listing_id="pid-newer",
        status=ListingStatus.DELISTED,
    )
    with ledger_db.write_transaction() as conn:
        conn.execute(
            "UPDATE channel_listings SET updated_at = ? WHERE listing_id = ?;",
            ("2026-01-01T00:00:00+09:00", older_listing_id),
        )
        conn.execute(
            "UPDATE channel_listings SET updated_at = ? WHERE listing_id = ?;",
            ("2026-12-31T00:00:00+09:00", newer_listing_id),
        )

    repository = StudioWorkspaceRepository(ledger_db)

    assert repository.latest_bunjang_remote_listing_id(sku_id) == "pid-newer"
    assert repository.latest_bunjang_remote_listing_id("missing") is None


def test_restore_liquidated_skus_is_atomic_across_the_whole_batch(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    restorable_id = _create_sku(ledger_db, "RESTORE", state=SkuState.ANALYZED)
    _add_media(ledger_db, restorable_id, tmp_path, "restore-front", sort_order=0)
    uow = LedgerUnitOfWork(ledger_db)
    from nnos.domain.entities import LiquidateTransitionCommand

    uow.liquidate_sku_and_delist_all(
        LiquidateTransitionCommand(
            sku_id=restorable_id,
            actor="pr30_test",
            reason="fixture",
        )
    )
    sold_id = _create_sku(ledger_db, "RESTORE-SOLD", state=SkuState.SOLD)
    repository = StudioWorkspaceRepository(ledger_db)

    with pytest.raises(InventoryAlreadyLockedError):
        repository.restore_liquidated_skus(
            [restorable_id, sold_id], actor="pr30_test"
        )
    still_liquidated = SkuRepository(ledger_db).get_sku(restorable_id)
    assert still_liquidated is not None
    assert still_liquidated.state == SkuState.LIQUIDATED

    restored = repository.restore_liquidated_skus([restorable_id], actor="pr30_test")
    assert [sku.sku_id for sku in restored] == [restorable_id]
    assert SkuRepository(ledger_db).get_sku(restorable_id).state == SkuState.PHOTOGRAPHED


def test_delete_or_hard_delete_skus_rolls_up_every_outcome(
    ledger_db: LedgerDatabase,
) -> None:
    draft_id = _create_sku(ledger_db, "DELETE-DRAFT", state=SkuState.PHOTOGRAPHED)
    hard_deleted_id = _create_sku(
        ledger_db, "DELETE-HARD", state=SkuState.LIQUIDATED
    )
    liquidate_id = _create_sku(ledger_db, "DELETE-LIQUIDATE", state=SkuState.LISTED)
    repository = StudioWorkspaceRepository(ledger_db)

    result = repository.delete_or_hard_delete_skus(
        [draft_id, hard_deleted_id, liquidate_id],
        liquidated_ids=[hard_deleted_id],
        actor="pr30_test",
        reason="studio_delete",
    )

    assert result.deleted_count == 1
    assert result.liquidated_count == 1
    assert result.hard_deleted_count == 1
    sku_repository = SkuRepository(ledger_db)
    assert sku_repository.get_sku(draft_id) is None
    assert sku_repository.get_sku(hard_deleted_id) is None
    liquidated = sku_repository.get_sku(liquidate_id)
    assert liquidated is not None and liquidated.state == SkuState.LIQUIDATED


def test_merge_skus_moves_media_liquidates_sources_and_records_event(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    target_id = _create_sku(ledger_db, "MERGE-TARGET", state=SkuState.LISTED)
    source_id = _create_sku(ledger_db, "MERGE-SOURCE", state=SkuState.LISTED)
    target_media_ids = [
        _add_media(
            ledger_db,
            target_id,
            tmp_path,
            f"merge-target-{index}",
            sort_order=index,
            captured_at=f"2026-12-13T10:0{index}:00+09:00",
        )
        for index in range(2)
    ]
    source_media_id = _add_media(
        ledger_db,
        source_id,
        tmp_path,
        "merge-source-0",
        sort_order=0,
        captured_at="2026-12-13T10:03:00+09:00",
    )
    repository = StudioWorkspaceRepository(ledger_db)

    repository.merge_skus(target_id, [source_id], actor="studio_workspace")

    sku_repository = SkuRepository(ledger_db)
    assert sku_repository.get_sku(source_id).state == SkuState.LIQUIDATED
    target_media = sku_repository.list_media(target_id)
    assert {media.media_id for media in target_media} == {
        *target_media_ids,
        source_media_id,
    }
    events = LedgerUnitOfWork(ledger_db).list_events(target_id)
    assert any(event.event_type == "SKU_MEDIA_MERGED" for event in events)


def test_split_sku_media_is_atomic_and_records_new_sku(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    source_id = _create_sku(ledger_db, "SPLIT-SOURCE", state=SkuState.LISTED)
    media_ids = tuple(
        _add_media(
            ledger_db,
            source_id,
            tmp_path,
            f"split-source-{index}",
            sort_order=index,
            captured_at=f"2026-12-13T11:0{index}:00+09:00",
        )
        for index in range(3)
    )
    sku_repository = SkuRepository(ledger_db)
    source = sku_repository.get_sku(source_id)
    assert source is not None
    current_media = sku_repository.list_media(source_id)
    repository = StudioWorkspaceRepository(ledger_db)

    created = repository.split_sku_media(
        source,
        media_ids=media_ids[:2],
        current_media=current_media,
        content_uid="pr-300-0b2-split",
        sku_code="NN-PR300B2-SPLIT",
        actor="studio_workspace",
    )

    assert created.state == SkuState.PHOTOGRAPHED
    assert {media.media_id for media in sku_repository.list_media(created.sku_id)} == set(
        media_ids[:2]
    )
    assert {
        media.media_id for media in sku_repository.list_media(source_id)
    } == {media_ids[2]}
    events = LedgerUnitOfWork(ledger_db).list_events(source_id)
    assert any(event.event_type == "SKU_MEDIA_SPLIT" for event in events)

    failed_content_uid = "pr-300-0b2-split-failed"
    with pytest.raises(ValueError):
        repository.split_sku_media(
            source,
            media_ids=(media_ids[2], "missing-media"),
            current_media=current_media,
            content_uid=failed_content_uid,
            sku_code="NN-PR300B2-SPLIT-FAILED",
            actor="studio_workspace",
        )
    with ledger_db.read_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM skus WHERE content_uid = ?;",
            (failed_content_uid,),
        ).fetchone()
    assert row is not None and row[0] == 0


@pytest.mark.parametrize(
    "source_path",
    _VIEW_SOURCES,
    ids=lambda path: path.stem,
)
def test_every_view_file_is_free_of_raw_sql(source_path: Path) -> None:
    source = source_path.read_text(encoding="utf-8")

    assert "read_connection(" not in source
    assert "write_transaction(" not in source
    assert ".execute(" not in source
