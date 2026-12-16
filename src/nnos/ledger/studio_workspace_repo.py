"""Repository ownership for Studio workspace reads and media transactions.

This module owns every SQLite query that used to live inside
``nnos.hud.views.studio_workspace``.  The view keeps only presentation concerns;
workspace filters, reconcile/link badges, and multi-row media transactions are
executed here with the same filters, ordering, and atomicity semantics.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from nnos.domain.entities import LiquidateTransitionCommand, Sku, SkuMedia
from nnos.domain.enums import ChannelCode, SkuState
from nnos.intelligence.grouping import sort_images_chronologically
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.grouping_cache_repo import GroupingCacheRepository
from nnos.ledger.mappers import row_to_sku
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork

_DRAFT_STATES = (
    SkuState.SOURCED,
    SkuState.PHOTOGRAPHED,
    SkuState.ANALYZED,
)

_RECONCILE_CHANNELS_SQL = """
SELECT sku_id, channel_code FROM channel_listings
WHERE listing_status = 'RECONCILE_REQUIRED'
UNION
SELECT sku_id, channel_code FROM outbox_jobs
WHERE status = 'RECONCILE_REQUIRED' AND job_type = 'PUBLISH';
"""

_LINKED_BUNJANG_SQL = """
SELECT DISTINCT sku_id FROM channel_listings
WHERE channel_code = 'bunjang'
  AND remote_listing_id IS NOT NULL
  AND remote_listing_id != '';
"""


@dataclass(frozen=True, slots=True)
class StudioWorkspaceSnapshot:
    """All ledger state needed to render one workspace inventory list."""

    skus: tuple[Sku, ...]
    reconcile_channels: Mapping[str, tuple[str, ...]]
    linked_bunjang_sku_ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class DeleteSkusResult:
    """Per-path outcome counts for a bulk workspace delete."""

    deleted_count: int
    liquidated_count: int
    hard_deleted_count: int


class StudioWorkspaceRepository:
    """Read filters and atomic media operations for :class:`StudioWorkspace`."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db
        self._skus = SkuRepository(db)
        self._uow = LedgerUnitOfWork(db)

    # --------------------------------------------------------------- reads

    def load_workspace(self, state: str) -> StudioWorkspaceSnapshot:
        """Load the filtered SKU list plus its hold/link badge state."""
        with self.db.read_connection() as conn:
            rows = self._workspace_rows(conn, state)
            hold_rows = conn.execute(_RECONCILE_CHANNELS_SQL).fetchall()
            linked_rows = conn.execute(_LINKED_BUNJANG_SQL).fetchall()

        channels_by_sku: dict[str, set[str]] = {}
        for row in hold_rows:
            channels_by_sku.setdefault(str(row["sku_id"]), set()).add(
                str(row["channel_code"])
            )
        return StudioWorkspaceSnapshot(
            skus=tuple(row_to_sku(row) for row in rows),
            reconcile_channels={
                sku_id: tuple(sorted(channels))
                for sku_id, channels in channels_by_sku.items()
            },
            linked_bunjang_sku_ids=frozenset(str(row["sku_id"]) for row in linked_rows),
        )

    def list_workspace_skus(self, state: str) -> list[Sku]:
        """Return SKUs matching the workspace state filter in database order."""
        with self.db.read_connection() as conn:
            rows = self._workspace_rows(conn, state)
        return [row_to_sku(row) for row in rows]

    def list_reconcile_channels(self) -> dict[str, tuple[str, ...]]:
        """Return SKU ids mapped to sorted channels holding reconciliation."""
        with self.db.read_connection() as conn:
            rows = conn.execute(_RECONCILE_CHANNELS_SQL).fetchall()
        channels_by_sku: dict[str, set[str]] = {}
        for row in rows:
            channels_by_sku.setdefault(str(row["sku_id"]), set()).add(
                str(row["channel_code"])
            )
        return {
            sku_id: tuple(sorted(channels))
            for sku_id, channels in channels_by_sku.items()
        }

    def list_linked_bunjang_sku_ids(self) -> frozenset[str]:
        """Return SKUs with any non-empty Bunjang remote listing id."""
        with self.db.read_connection() as conn:
            rows = conn.execute(_LINKED_BUNJANG_SQL).fetchall()
        return frozenset(str(row["sku_id"]) for row in rows)

    def sku_has_listing(self, sku_id: str) -> bool:
        """Return True when the SKU has ever had a real (non-DRAFT) channel listing."""
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM channel_listings
                WHERE sku_id = ?
                  AND NOT (
                    listing_status = 'DRAFT'
                    AND (remote_listing_id IS NULL OR remote_listing_id = '')
                  )
                LIMIT 1;
                """,
                (sku_id,),
            ).fetchone()
        return row is not None

    def list_unlisted_sku_ids(self) -> list[str]:
        """Return draft-state SKUs without an active channel listing."""
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT s.sku_id FROM skus AS s
                WHERE s.state IN (?, ?, ?)
                  AND NOT EXISTS (
                    SELECT 1 FROM channel_listings AS l
                    WHERE l.sku_id = s.sku_id AND l.listing_status = 'ACTIVE'
                  )
                ORDER BY s.sku_id;
                """,
                tuple(state.value for state in _DRAFT_STATES),
            ).fetchall()
        return [str(row["sku_id"]) for row in rows]

    def count_active_bunjang_listings(self, sku_ids: Sequence[str]) -> int:
        """Count distinct SKUs currently active on Bunjang within ``sku_ids``."""
        ids = tuple(sku_ids)
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self.db.read_connection() as conn:
            row = conn.execute(
                f"""
                SELECT COUNT(DISTINCT s.sku_id)
                FROM skus AS s JOIN channel_listings AS l ON l.sku_id = s.sku_id
                WHERE s.sku_id IN ({placeholders})
                  AND l.channel_code = 'bunjang'
                  AND l.listing_status = 'ACTIVE'
                  AND l.remote_listing_id IS NOT NULL
                  AND l.remote_listing_id != '';
                """,
                ids,
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def has_linked_bunjang_listing(self, sku_id: str) -> bool:
        """Return True when the SKU has a non-empty Bunjang remote listing."""
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM channel_listings WHERE sku_id = ? "
                "AND channel_code = 'bunjang' "
                "AND remote_listing_id IS NOT NULL AND remote_listing_id != '' LIMIT 1;",
                (sku_id,),
            ).fetchone()
        return row is not None

    def latest_bunjang_remote_listing_id(self, sku_id: str) -> str | None:
        """Return the most recently updated Bunjang remote listing id."""
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT remote_listing_id FROM channel_listings
                WHERE sku_id = ? AND channel_code = ?
                  AND remote_listing_id IS NOT NULL AND remote_listing_id != ''
                ORDER BY updated_at DESC LIMIT 1;
                """,
                (sku_id, ChannelCode.BUNJANG.value),
            ).fetchone()
        return str(row["remote_listing_id"]) if row is not None else None

    def _workspace_rows(
        self, conn: sqlite3.Connection, state: str
    ) -> list[sqlite3.Row]:
        """Run the exact historical workspace state-filter query."""
        draft_states = tuple(item.value for item in _DRAFT_STATES)
        if state in {"", "UNLISTED"}:
            rows = conn.execute(
                """
                SELECT s.* FROM skus AS s
                WHERE s.state IN (?, ?, ?)
                  AND COALESCE(
                    UPPER(json_extract(s.attributes_json, '$.bunjang_queue_status')),
                    ''
                  ) != 'QUEUED'
                  AND NOT EXISTS (
                    SELECT 1 FROM channel_listings AS active
                    WHERE active.sku_id = s.sku_id
                      AND active.listing_status = 'ACTIVE'
                  )
                  AND (
                    NOT EXISTS (
                      SELECT 1 FROM channel_listings AS l
                      WHERE l.sku_id = s.sku_id
                        AND NOT (
                          l.listing_status = 'DRAFT'
                          AND (
                            l.remote_listing_id IS NULL
                            OR l.remote_listing_id = ''
                          )
                        )
                    )
                    OR EXISTS (
                      SELECT 1 FROM channel_listings AS l
                      WHERE l.sku_id = s.sku_id
                        AND l.listing_status = 'RECONCILE_REQUIRED'
                    )
                    OR EXISTS (
                      SELECT 1 FROM outbox_jobs AS o
                      WHERE o.sku_id = s.sku_id
                        AND o.job_type = 'PUBLISH'
                        AND o.status = 'RECONCILE_REQUIRED'
                    )
                  );
                """,
                draft_states,
            ).fetchall()
        elif state == "SYNCED_ACTIVE":
            rows = conn.execute(
                """
                SELECT DISTINCT s.* FROM skus AS s
                WHERE s.state NOT IN (?, ?)
                  AND EXISTS (
                    SELECT 1 FROM channel_listings AS l
                    WHERE l.sku_id = s.sku_id
                      AND l.remote_listing_id IS NOT NULL
                      AND l.remote_listing_id != ''
                      AND l.listing_status != 'SOLD_HERE'
                  );
                """,
                (SkuState.SOLD.value, SkuState.LIQUIDATED.value),
            ).fetchall()
        elif state == "BUNJANG_DIRTY":
            rows = conn.execute(
                """
                SELECT DISTINCT s.* FROM skus AS s
                WHERE json_extract(s.attributes_json, '$.bunjang_sync_dirty') = 1
                  AND EXISTS (
                    SELECT 1 FROM channel_listings AS l
                    WHERE l.sku_id = s.sku_id
                      AND l.channel_code = 'bunjang'
                      AND l.remote_listing_id IS NOT NULL
                      AND l.remote_listing_id != ''
                  );
                """
            ).fetchall()
        elif state == "LISTED_ACTIVE":
            rows = conn.execute(
                """
                SELECT DISTINCT s.* FROM skus AS s
                WHERE s.state IN (?, ?)
                   OR EXISTS (
                       SELECT 1 FROM channel_listings AS l
                       WHERE l.sku_id = s.sku_id AND l.listing_status = 'ACTIVE'
                   );
                """,
                (
                    SkuState.LISTED.value,
                    SkuState.ROTATING.value,
                ),
            ).fetchall()
        elif state == "ACTIVE":
            rows = conn.execute(
                """
                SELECT DISTINCT s.* FROM skus AS s
                LEFT JOIN channel_listings AS l ON l.sku_id = s.sku_id
                WHERE s.state IN (?, ?, ?, ?, ?)
                   OR (l.listing_id IS NOT NULL
                       AND s.state NOT IN (?, ?));
                """,
                (
                    *draft_states,
                    SkuState.LISTED.value,
                    SkuState.ROTATING.value,
                    SkuState.SOLD.value,
                    SkuState.LIQUIDATED.value,
                ),
            ).fetchall()
        elif state:
            rows = conn.execute(
                "SELECT * FROM skus WHERE state = ?;", (state,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM skus;").fetchall()
        return rows

    # ---------------------------------------------------- atomic mutations

    def restore_liquidated_skus(
        self, sku_ids: Sequence[str], *, actor: str
    ) -> list[Sku]:
        """Restore a batch of liquidated SKUs in one indivisible transaction."""
        restored: list[Sku] = []
        with self.db.write_transaction():
            for sku_id in sku_ids:
                restored.append(self._uow.restore_liquidated_sku(sku_id, actor=actor))
        return restored

    def delete_or_hard_delete_skus(
        self,
        sku_ids: Sequence[str],
        *,
        liquidated_ids: Sequence[str],
        actor: str,
        reason: str,
    ) -> DeleteSkusResult:
        """Permanently purge liquidated rows and delete/liquidate the rest."""
        deleted_count = 0
        liquidated_count = 0
        hard_deleted_count = 0
        liquidated_set = tuple(liquidated_ids)
        with self.db.write_transaction():
            if liquidated_set:
                hard_deleted_count = self._skus.hard_delete_skus(liquidated_set)
            for sku_id in sku_ids:
                if sku_id in liquidated_set:
                    continue
                outcome = self._uow.delete_or_liquidate_sku(
                    sku_id,
                    actor=actor,
                    reason=reason,
                )
                if outcome == "deleted":
                    deleted_count += 1
                else:
                    liquidated_count += 1
        return DeleteSkusResult(
            deleted_count=deleted_count,
            liquidated_count=liquidated_count,
            hard_deleted_count=hard_deleted_count,
        )

    def merge_skus(
        self,
        target_id: str,
        source_ids: Sequence[str],
        *,
        actor: str,
    ) -> None:
        """Move every source photo into ``target_id`` and liquidate the source."""
        target = self._skus.get_sku(target_id)
        if target is None or target.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
            raise ValueError("판매/폐기된 상품은 병합 대상으로 사용할 수 없습니다.")
        with self.db.write_transaction():
            moved_ids: list[str] = []
            source_media_by_id = {
                source_id: self._skus.list_media(source_id) for source_id in source_ids
            }
            target_media_before = self._skus.list_media(target_id)
            for source_id in source_ids:
                source = self._skus.get_sku(source_id)
                if source is None or source.state in {
                    SkuState.SOLD,
                    SkuState.LIQUIDATED,
                }:
                    raise ValueError("판매/폐기된 상품은 병합할 수 없습니다.")
                moved = self._skus.transfer_media(source_id, target_id)
                moved_ids.extend(item.media_id for item in moved)
                self._uow.liquidate_sku_and_delist_all(
                    LiquidateTransitionCommand(
                        sku_id=source_id,
                        actor=actor,
                        reason=f"merged_into:{target_id}",
                    )
                )
            self._learn_merged_boundaries(
                target_media_before,
                source_media_by_id,
            )
            self._uow.record_sku_media_change(
                target_id,
                event_type="SKU_MEDIA_MERGED",
                actor=actor,
                payload={
                    "source_sku_ids": list(source_ids),
                    "media_ids": moved_ids,
                },
            )

    def split_sku_media(
        self,
        source: Sku,
        *,
        media_ids: tuple[str, ...],
        current_media: Sequence[SkuMedia],
        content_uid: str,
        sku_code: str,
        actor: str,
    ) -> Sku:
        """Create a new photographed SKU by moving selected media atomically."""
        with self.db.write_transaction():
            created = self._uow.register_sku(
                sku_code=sku_code,
                content_uid=content_uid,
                title=source.title,
                brand=source.brand,
                size=source.size,
                category=source.category,
                gender_target=source.gender_target,
                base_list_price_krw=source.base_list_price_krw,
                band_list_price_krw=source.band_list_price_krw,
                actor=actor,
            )
            moved = self._skus.transfer_media(
                source.sku_id, created.sku_id, media_ids=media_ids
            )
            created = self._uow.transition_sku_state(
                created.sku_id,
                SkuState.PHOTOGRAPHED,
                event_type="SKU_PHOTOGRAPHED",
                actor=actor,
                payload={"photo_count": len(moved), "content_uid": content_uid},
            )
            self._uow.record_sku_media_change(
                source.sku_id,
                event_type="SKU_MEDIA_SPLIT",
                actor=actor,
                payload={
                    "new_sku_id": created.sku_id,
                    "media_ids": list(media_ids),
                },
            )
            selected_set = set(media_ids)
            cache = GroupingCacheRepository(self.db)
            for before, after in zip(current_media, current_media[1:], strict=False):
                if (before.media_id in selected_set) == (
                    after.media_id in selected_set
                ):
                    continue
                cache.record_boundary_decision(
                    after_image_sha256=before.original_sha256,
                    before_image_sha256=after.original_sha256,
                    after_shot_type=before.shot_type.value,
                    before_shot_type=after.shot_type.value,
                    is_cut=True,
                )
        return created

    def _learn_merged_boundaries(
        self,
        target_media: Sequence[SkuMedia],
        source_media_by_id: Mapping[str, Sequence[SkuMedia]],
    ) -> None:
        """Record the exact adjacent photos whose product boundary the user merged."""
        all_media = [*target_media]
        media_owner = {item.media_id: "target" for item in target_media}
        for source_id, media_items in source_media_by_id.items():
            all_media.extend(media_items)
            media_owner.update({item.media_id: source_id for item in media_items})
        by_path = {str(Path(item.original_path)): item for item in all_media}
        captured_times: dict[Path, datetime] = {}
        for item in all_media:
            if item.captured_at is None:
                continue
            try:
                captured_at = datetime.fromisoformat(item.captured_at)
            except ValueError:
                continue
            if captured_at.tzinfo is None:
                captured_at = captured_at.replace(tzinfo=UTC)
            captured_times[Path(item.original_path)] = captured_at
        ordered_paths = sort_images_chronologically(
            (Path(item.original_path) for item in all_media),
            captured_times,
        )
        cache = GroupingCacheRepository(self.db)
        for before_path, after_path in zip(ordered_paths, ordered_paths[1:], strict=False):
            before = by_path[str(before_path)]
            after = by_path[str(after_path)]
            if media_owner[before.media_id] == media_owner[after.media_id]:
                continue
            cache.record_boundary_decision(
                after_image_sha256=before.original_sha256,
                before_image_sha256=after.original_sha256,
                after_shot_type=before.shot_type.value,
                before_shot_type=after.shot_type.value,
                is_cut=False,
            )
