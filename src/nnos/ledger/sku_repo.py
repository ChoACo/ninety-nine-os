"""Typed repository for ``skus`` and ``sku_media`` SSOT rows."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from nnos.domain.entities import Sku, SkuMedia, generate_id, kst_now_iso
from nnos.domain.enums import (
    ACTIVE_LISTING_STATUSES,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    OutboxJobStatus,
    OutboxJobType,
    ShotType,
    SkuState,
    StorageTier,
)
from nnos.domain.media_order import sort_media_persisted
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.errors import (
    DuplicateContentUidError,
    DuplicateMediaError,
    DuplicateSkuCodeError,
    OptimisticLockError,
    SkuNotFoundError,
)
from nnos.ledger.mappers import row_to_sku, row_to_sku_media
from nnos.media.working_master import managed_roots_for_db, safe_delete_managed_files


def _non_negative_int(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field} must be an integer, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{field} must be >= 0, got {value}")
    return value


_TEXT_FIELDS: dict[str, str] = {
    "sku_code": "sku_code",
    "title": "title",
    "seo_title": "seo_title",
    "brand": "brand",
    "size": "size",
    "category": "category",
    "color": "color",
    "material": "material",
    "condition_grade": "condition_grade",
    "condition_notes": "condition_notes",
    "description": "description",
}
_ENUM_FIELDS: dict[str, str] = {
    "state": "state",
    "gender_target": "gender_target",
    "sold_channel": "sold_channel",
}
_NULLABLE_TEXT_FIELDS: dict[str, str] = {
    "sold_account_id": "sold_account_id",
    "sold_reference_url": "sold_reference_url",
}
_MONEY_FIELDS: dict[str, str] = {
    "sourcing_cost_krw": "sourcing_cost_krw",
    "base_list_price_krw": "base_list_price_krw",
    "band_list_price_krw": "band_list_price_krw",
    "final_sold_price": "final_sold_price",
}
_TIME_FIELDS: dict[str, str] = {
    "first_listed_at": "first_listed_at",
    "sold_at": "sold_at",
    "liquidated_at": "liquidated_at",
}
_JSON_FIELDS: dict[str, str] = {
    "measurements": "measurements_json",
    "attributes": "attributes_json",
}


class SkuRepository:
    """CRUD and optimistic-locking repository for master SKU inventory."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    def _schedule_managed_media_cleanup(self, paths: Sequence[str | None]) -> None:
        candidates = tuple(Path(path) for path in paths if path)
        if not candidates:
            return
        roots = managed_roots_for_db(self.db)
        self.db.after_commit(
            lambda: safe_delete_managed_files(candidates, roots, db=self.db)
        )

    # ------------------------------------------------------------------ SKUs

    def create_sku(
        self,
        *,
        sku_code: str,
        content_uid: str,
        sku_id: str | None = None,
        state: SkuState = SkuState.SOURCED,
        title: str = "",
        seo_title: str = "",
        brand: str = "",
        size: str = "Free",
        category: str = "기타",
        gender_target: GenderTarget = GenderTarget.MEN,
        color: str = "",
        material: str = "",
        condition_grade: str = "사용감 적음",
        condition_notes: str = "",
        description: str = "",
        measurements: Mapping[str, Any] | None = None,
        attributes: Mapping[str, Any] | None = None,
        sourcing_cost_krw: int = 0,
        base_list_price_krw: int = 0,
        band_list_price_krw: int = 0,
        final_sold_price: int | None = None,
        sold_channel: ChannelCode | None = None,
        sold_account_id: str | None = None,
        sold_reference_url: str | None = None,
        sourced_at: str | None = None,
    ) -> Sku:
        """Insert a SKU row, raising typed errors for duplicate identity keys."""
        assigned_id = sku_id or generate_id("sku")
        now_str = kst_now_iso()
        sourcing_cost = _non_negative_int(sourcing_cost_krw, field="sourcing_cost_krw")
        base_price = _non_negative_int(base_list_price_krw, field="base_list_price_krw")
        band_price = _non_negative_int(band_list_price_krw, field="band_list_price_krw")
        sold_price = (
            _non_negative_int(final_sold_price, field="final_sold_price")
            if final_sold_price is not None
            else None
        )

        with self.db.write_transaction() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO skus (
                        sku_id, sku_code, content_uid, state, lock_version,
                        title, seo_title, brand, size, category, gender_target,
                        color, material, condition_grade, condition_notes, description,
                        measurements_json, attributes_json,
                        sourcing_cost_krw, base_list_price_krw, band_list_price_krw,
                        final_sold_price, sold_channel, sold_account_id, sold_reference_url,
                        sourced_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?
                    );
                    """,
                    (
                        assigned_id,
                        sku_code,
                        content_uid,
                        state.value,
                        title,
                        seo_title,
                        brand,
                        size,
                        category,
                        gender_target.value,
                        color,
                        material,
                        condition_grade,
                        condition_notes,
                        description,
                        json.dumps(dict(measurements or {}), ensure_ascii=False, sort_keys=True),
                        json.dumps(dict(attributes or {}), ensure_ascii=False, sort_keys=True),
                        sourcing_cost,
                        base_price,
                        band_price,
                        sold_price,
                        sold_channel.value if sold_channel is not None else None,
                        sold_account_id,
                        sold_reference_url,
                        sourced_at or now_str,
                        now_str,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                message = str(exc)
                if "skus.content_uid" in message:
                    raise DuplicateContentUidError(
                        f"content_uid already exists: {content_uid}"
                    ) from exc
                if "skus.sku_code" in message:
                    raise DuplicateSkuCodeError(
                        f"sku_code already exists: {sku_code}"
                    ) from exc
                raise
            return row_to_sku(self._fetch_sku_row(conn, assigned_id))

    def get_sku(self, sku_id: str) -> Sku | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM skus WHERE sku_id = ?;", (sku_id,)
            ).fetchone()
        return row_to_sku(row) if row is not None else None

    def get_by_sku_code(self, sku_code: str) -> Sku | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM skus WHERE sku_code = ?;", (sku_code,)
            ).fetchone()
        return row_to_sku(row) if row is not None else None

    def get_by_content_uid(self, content_uid: str) -> Sku | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM skus WHERE content_uid = ?;", (content_uid,)
            ).fetchone()
        return row_to_sku(row) if row is not None else None

    def import_bunjang_recovery_sku(
        self,
        *,
        pid: str,
        title: str,
        price_krw: int,
        description: str,
        images: Sequence[tuple[str, str]],
        account_id: str = "default",
        bunjang_hidden: bool = True,
        brand: str = "",
        size: str = "Free",
        category: str = "기타",
        gender_target: GenderTarget = GenderTarget.UNISEX,
        garment_season: str = "SPRING_FALL",
        market_tier: str = "MAINSTREAM",
        bunjang_category_id: str = "",
        bunjang_views: int = 0,
        bunjang_likes: int | None = None,
        bunjang_registered_at: str | None = None,
        bunjang_modified_at: str | None = None,
        synced_now: bool = False,
        allow_empty_images: bool = False,
    ) -> str | None:
        """Atomically create one listed SKU, its photos, and Bunjang listing.

        ``images`` contains (source path, SHA-256) pairs. Source files are never
        moved or modified. A pre-existing Bunjang remote ID returns ``None``.
        """
        if not pid.isdigit():
            raise ValueError("Bunjang PID must contain only digits")
        if not images and not allow_empty_images:
            raise ValueError("At least one recovery image is required")

        from nnos.ledger.listing_repo import ListingRepository

        with self.db.write_transaction() as conn:
            existing = conn.execute(
                """
                SELECT 1 FROM channel_listings
                WHERE channel_code = ? AND remote_listing_id = ?
                LIMIT 1;
                """,
                (ChannelCode.BUNJANG.value, pid),
            ).fetchone()
            if existing is not None:
                return None

            attrs: dict[str, Any] = {
                "bunjang_pid": pid,
                "bunjang_remote_title": title,
                "bunjang_hidden": bool(bunjang_hidden),
                "bunjang_sync_dirty": False,
                "bunjang_dirty_fields": [],
                "imported_from_bunjang": True,
                "bunjang_views": max(0, int(bunjang_views)),
                "garment_season": str(garment_season or "SPRING_FALL").upper(),
                "market_tier": str(market_tier or "MAINSTREAM").upper(),
            }
            if bunjang_category_id:
                attrs["bunjang_category_id"] = str(bunjang_category_id)
            if bunjang_likes is not None and bunjang_likes >= 0:
                attrs["bunjang_likes"] = int(bunjang_likes)
            if bunjang_registered_at:
                attrs["bunjang_registered_at"] = bunjang_registered_at
            if bunjang_modified_at:
                attrs["bunjang_modified_at"] = bunjang_modified_at

            sku = self.create_sku(
                sku_code=pid,
                content_uid=f"bunjang-pid-{pid}",
                state=SkuState.LISTED,
                title=title,
                brand=brand,
                size=size or "Free",
                category=category or "기타",
                gender_target=gender_target,
                description=description,
                base_list_price_krw=price_krw,
                band_list_price_krw=price_krw,
                attributes=attrs,
            )
            for sort_order, (source_path, digest) in enumerate(images):
                self.add_media(
                    sku_id=sku.sku_id,
                    original_path=source_path,
                    original_sha256=digest,
                    sort_order=sort_order,
                    is_primary=sort_order == 0,
                )
            synced_at = kst_now_iso() if synced_now else None
            channel_payload: dict[str, Any] = {
                "bunjang_hidden": bool(bunjang_hidden),
                "bunjang_remote_title": title,
                "bunjang_remote_price_krw": price_krw,
                "bunjang_views": max(0, int(bunjang_views)),
            }
            if bunjang_likes is not None and bunjang_likes >= 0:
                channel_payload["bunjang_likes"] = int(bunjang_likes)
            if bunjang_registered_at:
                channel_payload["bunjang_registered_at"] = bunjang_registered_at
            if bunjang_modified_at:
                channel_payload["bunjang_modified_at"] = bunjang_modified_at
            if synced_at:
                channel_payload["bunjang_metrics_synced_at"] = synced_at

            ListingRepository(self.db).create_listing(
                sku_id=sku.sku_id,
                channel_code=ChannelCode.BUNJANG,
                account_id=account_id,
                remote_listing_id=pid,
                remote_url=f"https://m.bunjang.co.kr/products/{pid}",
                listed_price_krw=price_krw,
                listing_status=(
                    ListingStatus.DELISTED
                    if (synced_now and bunjang_hidden)
                    else ListingStatus.ACTIVE
                ),
                channel_payload=channel_payload,
                last_synced_at=synced_at,
                published_at=bunjang_registered_at or None,
            )
            return sku.sku_id

    def reconcile_bunjang_sku_codes(self) -> dict[str, int]:
        """Align linked Bunjang SKU codes with unique remote PIDs when safe.

        A SKU linked to multiple distinct PIDs is ambiguous and is left alone.
        A PID already used as another SKU's master code is also left unchanged
        to preserve the unique ``sku_code`` constraint and the existing record.
        """
        updated_count = 0
        conflict_count = 0
        ambiguous_count = 0
        with self.db.write_transaction() as conn:
            rows = conn.execute(
                """
                SELECT s.sku_id, s.sku_code, s.lock_version,
                       l.remote_listing_id
                FROM skus AS s
                JOIN channel_listings AS l ON l.sku_id = s.sku_id
                WHERE l.channel_code = ?
                  AND l.remote_listing_id IS NOT NULL
                  AND l.remote_listing_id != ''
                ORDER BY s.sku_id, l.updated_at DESC, l.listing_id;
                """,
                (ChannelCode.BUNJANG.value,),
            ).fetchall()
            pids_by_sku: dict[str, set[str]] = {}
            sku_rows: dict[str, sqlite3.Row] = {}
            for row in rows:
                sku_id = str(row["sku_id"])
                pid = str(row["remote_listing_id"])
                if pid.isdigit():
                    pids_by_sku.setdefault(sku_id, set()).add(pid)
                    sku_rows[sku_id] = row

            for sku_id, pids in pids_by_sku.items():
                if len(pids) != 1:
                    ambiguous_count += 1
                    continue
                pid = next(iter(pids))
                row = sku_rows[sku_id]
                if str(row["sku_code"]) == pid:
                    continue
                collision = conn.execute(
                    "SELECT 1 FROM skus WHERE sku_code = ? AND sku_id != ? LIMIT 1;",
                    (pid, sku_id),
                ).fetchone()
                if collision is not None:
                    conflict_count += 1
                    continue
                cursor = conn.execute(
                    """
                    UPDATE skus
                    SET sku_code = ?, lock_version = lock_version + 1, updated_at = ?
                    WHERE sku_id = ? AND lock_version = ?;
                    """,
                    (pid, kst_now_iso(), sku_id, int(row["lock_version"])),
                )
                if cursor.rowcount != 1:
                    raise OptimisticLockError(
                        f"Concurrent modification detected while reconciling {sku_id}"
                    )
                updated_count += 1
        return {
            "updated_count": updated_count,
            "conflict_count": conflict_count,
            "ambiguous_count": ambiguous_count,
        }

    def mark_bunjang_sync_dirty(
        self, sku_id: str, changed_fields: Sequence[str]
    ) -> bool:
        """Record unique changed areas only for SKUs linked to a Bunjang PID."""
        fields = tuple(dict.fromkeys(field for field in changed_fields if field))
        if not fields:
            return False
        with self.db.write_transaction() as conn:
            return self._mark_bunjang_sync_dirty_with_conn(conn, sku_id, fields)

    def _mark_bunjang_sync_dirty_with_conn(
        self,
        conn: sqlite3.Connection,
        sku_id: str,
        changed_fields: Sequence[str],
    ) -> bool:
        row = conn.execute(
            "SELECT * FROM skus WHERE sku_id = ?;", (sku_id,)
        ).fetchone()
        if row is None:
            return False
        listing = conn.execute(
            """
            SELECT remote_listing_id FROM channel_listings
            WHERE sku_id = ? AND channel_code = ?
              AND remote_listing_id IS NOT NULL AND remote_listing_id != ''
            ORDER BY updated_at DESC LIMIT 1;
            """,
            (sku_id, ChannelCode.BUNJANG.value),
        ).fetchone()
        if listing is None:
            return False

        sku = row_to_sku(row)
        attributes = dict(sku.attributes)
        remote_pid = str(listing["remote_listing_id"])
        attributes.setdefault("bunjang_pid", remote_pid)
        existing_fields = attributes.get("bunjang_dirty_fields", [])
        dirty_fields = (
            [str(field) for field in existing_fields]
            if isinstance(existing_fields, list)
            else []
        )
        for field in changed_fields:
            if field not in dirty_fields:
                dirty_fields.append(field)
        attributes["bunjang_sync_dirty"] = True
        attributes["bunjang_dirty_fields"] = dirty_fields
        self.update_sku(
            sku_id,
            expected_lock_version=sku.lock_version,
            attributes=attributes,
        )
        return True

    def content_uid_exists(self, content_uid: str) -> bool:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM skus WHERE content_uid = ? LIMIT 1;", (content_uid,)
            ).fetchone()
        return row is not None

    def list_by_state(self, state: SkuState) -> list[Sku]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM skus WHERE state = ? ORDER BY sku_code ASC;",
                (state.value,),
            ).fetchall()
        return [row_to_sku(row) for row in rows]

    def list_by_brand(self, brand: str) -> list[Sku]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM skus WHERE brand = ? ORDER BY sku_code ASC;", (brand,)
            ).fetchall()
        return [row_to_sku(row) for row in rows]

    def update_sku(
        self,
        sku_id: str,
        *,
        expected_lock_version: int,
        **fields: object,
    ) -> Sku:
        """Patch SKU columns with optimistic ``lock_version`` enforcement.

        Terminal transitions must still go through ``LedgerUnitOfWork`` so that
        cross-channel delists and outbox jobs commit atomically.
        """
        assignments, values = _build_sku_assignments(fields)
        with self.db.write_transaction() as conn:
            current = row_to_sku(self._fetch_sku_row(conn, sku_id))
            if current.lock_version != expected_lock_version:
                raise OptimisticLockError(
                    f"Lock version mismatch for {sku_id}: "
                    f"expected {expected_lock_version}, actual {current.lock_version}"
                )
            if not assignments:
                return current

            now_str = kst_now_iso()
            columns_sql = ", ".join(f"{column} = ?" for column in assignments)
            cursor = conn.execute(
                f"""
                UPDATE skus
                SET {columns_sql},
                    lock_version = lock_version + 1,
                    updated_at = ?
                WHERE sku_id = ? AND lock_version = ?;
                """,
                (*values, now_str, sku_id, expected_lock_version),
            )
            if cursor.rowcount != 1:
                raise OptimisticLockError(
                    f"Concurrent modification detected on {sku_id}"
                )
            return row_to_sku(self._fetch_sku_row(conn, sku_id))

    def delete_sku(self, sku_id: str) -> bool:
        with self.db.write_transaction() as conn:
            cursor = conn.execute("DELETE FROM skus WHERE sku_id = ?;", (sku_id,))
            return cursor.rowcount == 1

    def purge_unlisted_sku(self, sku_id: str) -> bool:
        """Hard-delete an unpublished draft and clean unreferenced managed files.

        Listing history is authoritative: even a draft-looking SKU with one or
        more channel listing rows must be retained for audited liquidation.
        User-owned source files are never removed; only guarded managed roots are.
        """
        draft_states = (
            SkuState.SOURCED.value,
            SkuState.PHOTOGRAPHED.value,
            SkuState.ANALYZED.value,
        )
        with self.db.write_transaction() as conn:
            row = conn.execute(
                "SELECT state FROM skus WHERE sku_id = ?;", (sku_id,)
            ).fetchone()
            if row is None:
                return False
            state = str(row["state"])
            if state not in draft_states:
                raise ValueError(f"SKU {sku_id} is not an unlisted draft: {state}")
            listing_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM channel_listings WHERE sku_id = ?;",
                    (sku_id,),
                ).fetchone()[0]
            )
            if listing_count:
                raise ValueError(
                    f"SKU {sku_id} has {listing_count} channel listing record(s)"
                )
            active_jobs = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM outbox_jobs
                    WHERE sku_id = ?
                      AND (job_type != 'PUBLISH'
                           OR status IN ('IN_FLIGHT', 'RECONCILE_REQUIRED'));
                    """,
                    (sku_id,),
                ).fetchone()[0]
            )
            if active_jobs:
                raise ValueError(
                    f"SKU {sku_id} has active or non-publication outbox jobs"
                )

            media_rows = conn.execute(
                "SELECT original_path, studio_path FROM sku_media WHERE sku_id = ?;",
                (sku_id,),
            ).fetchall()
            self._schedule_managed_media_cleanup(
                tuple(
                    str(row[field]) if row[field] else None
                    for row in media_rows
                    for field in ("original_path", "studio_path")
                )
            )

            # The migration permits deleting events only while the parent is a
            # draft. Delete references before the SKU because the schema uses
            # RESTRICT rather than cascading foreign keys.
            conn.execute("DELETE FROM sku_events WHERE sku_id = ?;", (sku_id,))
            conn.execute("DELETE FROM sku_media WHERE sku_id = ?;", (sku_id,))
            conn.execute("DELETE FROM sku_embeddings WHERE sku_id = ?;", (sku_id,))
            conn.execute("DELETE FROM band_rotation_state WHERE sku_id = ?;", (sku_id,))
            conn.execute("DELETE FROM outbox_jobs WHERE sku_id = ?;", (sku_id,))
            existing_tables = {
                str(row["name"])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table';"
                ).fetchall()
            }
            for optional_table in (
                "cross_channel_links",
                "sale_outcomes",
                "optimization_proposals",
            ):
                if optional_table in existing_tables:
                    conn.execute(
                        f"DELETE FROM {optional_table} WHERE sku_id = ?;", (sku_id,)
                    )
            if "band_market_posts" in existing_tables:
                cols = {
                    str(c["name"])
                    for c in conn.execute("PRAGMA table_info(band_market_posts);").fetchall()
                }
                if "sku_id" in cols:
                    conn.execute(
                        "UPDATE band_market_posts SET sku_id = NULL WHERE sku_id = ?;",
                        (sku_id,),
                    )
            cursor = conn.execute("DELETE FROM skus WHERE sku_id = ?;", (sku_id,))
            return cursor.rowcount == 1

    def hard_delete_skus(self, sku_ids: Sequence[str]) -> int:
        """Permanently remove draft or explicitly selected liquidated SKUs.

        Managed media is cleaned after commit; external source files are protected.
        SOLD and currently listed/rotating inventory remain protected.
        """
        unique_ids = tuple(dict.fromkeys(sku_ids))
        if not unique_ids:
            return 0

        allowed_states = {
            SkuState.SOURCED.value,
            SkuState.PHOTOGRAPHED.value,
            SkuState.ANALYZED.value,
            SkuState.LIQUIDATED.value,
        }
        placeholders = ", ".join("?" for _ in unique_ids)
        with self.db.write_transaction() as conn:
            rows = conn.execute(
                f"SELECT sku_id, state FROM skus WHERE sku_id IN ({placeholders});",
                unique_ids,
            ).fetchall()
            states = {str(row["sku_id"]): str(row["state"]) for row in rows}
            invalid = {
                sku_id: states[sku_id]
                for sku_id in unique_ids
                if sku_id in states and states[sku_id] not in allowed_states
            }
            if invalid:
                detail = ", ".join(f"{sku_id}={state}" for sku_id, state in invalid.items())
                raise ValueError(f"SKU 상태는 영구 삭제할 수 없습니다: {detail}")

            for sku_id, state in states.items():
                if state not in {
                    SkuState.SOURCED.value,
                    SkuState.PHOTOGRAPHED.value,
                    SkuState.ANALYZED.value,
                }:
                    continue
                listing_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM channel_listings WHERE sku_id = ?;",
                        (sku_id,),
                    ).fetchone()[0]
                )
                if listing_count:
                    raise ValueError(
                        f"SKU {sku_id} has {listing_count} channel listing record(s)"
                    )
                active_jobs = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) FROM outbox_jobs
                        WHERE sku_id = ?
                          AND (job_type != 'PUBLISH'
                               OR status IN ('IN_FLIGHT', 'RECONCILE_REQUIRED'));
                        """,
                        (sku_id,),
                    ).fetchone()[0]
                )
                if active_jobs:
                    raise ValueError(
                        f"SKU {sku_id} has active or non-publication outbox jobs"
                    )

            existing_ids = tuple(sku_id for sku_id in unique_ids if sku_id in states)
            if not existing_ids:
                return 0
            selected_placeholders = ", ".join("?" for _ in existing_ids)
            params: tuple[object, ...] = existing_ids
            media_rows = conn.execute(
                f"SELECT original_path, studio_path FROM sku_media "
                f"WHERE sku_id IN ({selected_placeholders});",
                params,
            ).fetchall()
            self._schedule_managed_media_cleanup(
                tuple(
                    str(row[field]) if row[field] else None
                    for row in media_rows
                    for field in ("original_path", "studio_path")
                )
            )

            # Child references use RESTRICT FKs, so remove them in dependency order.
            conn.execute(
                f"DELETE FROM outbox_jobs WHERE sku_id IN ({selected_placeholders});",
                params,
            )
            conn.execute(
                f"DELETE FROM channel_listings WHERE sku_id IN ({selected_placeholders});",
                params,
            )
            rotation_tables = conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name LIKE 'band_rotation%';"
            ).fetchall()
            for table_row in rotation_tables:
                table = str(table_row["name"])
                quoted_table = '"' + table.replace('"', '""') + '"'
                columns = conn.execute(f"PRAGMA table_info({quoted_table});").fetchall()
                if any(str(column["name"]) == "sku_id" for column in columns):
                    conn.execute(
                        f"DELETE FROM {quoted_table} "
                        f"WHERE sku_id IN ({selected_placeholders});",
                        params,
                    )
            conn.execute(
                f"DELETE FROM sku_media WHERE sku_id IN ({selected_placeholders});",
                params,
            )
            conn.execute(
                f"DELETE FROM sku_embeddings WHERE sku_id IN ({selected_placeholders});",
                params,
            )
            conn.execute(
                f"DELETE FROM sku_events WHERE sku_id IN ({selected_placeholders});",
                params,
            )
            existing_tables = {
                str(row["name"])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table';"
                ).fetchall()
            }
            for optional_table in (
                "cross_channel_links",
                "sale_outcomes",
                "optimization_proposals",
            ):
                if optional_table in existing_tables:
                    conn.execute(
                        f"DELETE FROM {optional_table} "
                        f"WHERE sku_id IN ({selected_placeholders});",
                        params,
                    )
            if "band_market_posts" in existing_tables:
                cols = {
                    str(c["name"])
                    for c in conn.execute("PRAGMA table_info(band_market_posts);").fetchall()
                }
                if "sku_id" in cols:
                    conn.execute(
                        "UPDATE band_market_posts SET sku_id = NULL "
                        f"WHERE sku_id IN ({selected_placeholders});",
                        params,
                    )
            cursor = conn.execute(
                f"DELETE FROM skus WHERE sku_id IN ({selected_placeholders});",
                params,
            )
            return cursor.rowcount

    def release_unlisted_reconcile(
        self,
        sku_id: str,
        channel_code: ChannelCode,
        *,
        account_id: str = "default",
        listing_id: str | None = None,
        job_id: str | None = None,
        actor: str = "studio_workspace",
    ) -> int:
        """Clear a verified-not-published reconciliation hold for one channel.

        The operator must verify that the marketplace submission did not create a
        listing before invoking this method. Matching quarantine rows are removed
        so the SKU can be published again or hard-deleted as an unpublished draft.
        """
        now = kst_now_iso()
        with self.db.write_transaction() as conn:
            sku_row = self._fetch_sku_row(conn, sku_id)
            listing_sql = """
                SELECT listing_id FROM channel_listings
                WHERE sku_id = ? AND channel_code = ? AND account_id = ?
                  AND listing_status = ?
            """
            listing_params: list[object] = [
                sku_id,
                channel_code.value,
                account_id,
                ListingStatus.RECONCILE_REQUIRED.value,
            ]
            if listing_id is not None:
                listing_sql += " AND listing_id = ?"
                listing_params.append(listing_id)
            listing_rows = conn.execute(listing_sql, tuple(listing_params)).fetchall()
            listing_ids = {str(row["listing_id"]) for row in listing_rows}

            job_sql = """
                SELECT job_id, listing_id FROM outbox_jobs
                WHERE sku_id = ? AND channel_code = ? AND account_id = ?
                  AND job_type = ? AND status = ?
            """
            job_params: list[object] = [
                sku_id,
                channel_code.value,
                account_id,
                OutboxJobType.PUBLISH.value,
                OutboxJobStatus.RECONCILE_REQUIRED.value,
            ]
            if job_id is not None:
                job_sql += " AND job_id = ?"
                job_params.append(job_id)
            if listing_id is not None:
                job_sql += " AND listing_id = ?"
                job_params.append(listing_id)
            job_rows = conn.execute(job_sql, tuple(job_params)).fetchall()
            job_ids = {str(row["job_id"]) for row in job_rows}

            if job_id is not None and not job_ids:
                raise ValueError(
                    f"출고 확인필요 PUBLISH 작업을 찾을 수 없습니다: {job_id}"
                )
            if not listing_ids and not job_ids:
                raise ValueError("해당 채널에 해제할 미등록 출고 보류가 없습니다.")

            if listing_id is None and job_id is not None:
                listing_ids.update(
                    str(row["listing_id"])
                    for row in job_rows
                    if row["listing_id"] is not None
                )
            elif listing_id is not None:
                listing_ids.add(listing_id)

            # Remove quarantined publish jobs first because they may reference the
            # corresponding channel listing row.
            if job_ids:
                placeholders = ", ".join("?" for _ in job_ids)
                conn.execute(
                    f"DELETE FROM outbox_jobs WHERE job_id IN ({placeholders});",
                    tuple(sorted(job_ids)),
                )
            removed_listings = 0
            if listing_ids:
                placeholders = ", ".join("?" for _ in listing_ids)
                cursor = conn.execute(
                    f"""
                    DELETE FROM channel_listings
                    WHERE listing_id IN ({placeholders}) AND sku_id = ?
                      AND channel_code = ? AND account_id = ?
                      AND listing_status IN (?, ?);
                    """,
                    (
                        *sorted(listing_ids),
                        sku_id,
                        channel_code.value,
                        account_id,
                        ListingStatus.RECONCILE_REQUIRED.value,
                        ListingStatus.DRAFT.value,
                    ),
                )
                removed_listings = cursor.rowcount

            current_state = SkuState(str(sku_row["state"]))
            if current_state in {SkuState.LISTED, SkuState.ROTATING}:
                active_statuses = tuple(status.value for status in ACTIVE_LISTING_STATUSES)
                placeholders = ", ".join("?" for _ in active_statuses)
                active = conn.execute(
                    f"""
                    SELECT 1 FROM channel_listings
                    WHERE sku_id = ? AND listing_status IN ({placeholders}) LIMIT 1;
                    """,
                    (sku_id, *active_statuses),
                ).fetchone()
                if active is None:
                    conn.execute(
                        "UPDATE skus SET state = ?, lock_version = lock_version + 1, "
                        "updated_at = ? WHERE sku_id = ?;",
                        (SkuState.ANALYZED.value, now, sku_id),
                    )
                    from nnos.ledger.unit_of_work import LedgerUnitOfWork

                    LedgerUnitOfWork._append_event(
                        conn,
                        sku_id=sku_id,
                        from_state=current_state,
                        to_state=SkuState.ANALYZED,
                        event_type="UNLISTED_RECONCILE_RELEASED",
                        actor=actor,
                        correlation_id=generate_id("cor"),
                        payload={
                            "channel_code": channel_code.value,
                            "listing_ids": sorted(listing_ids),
                            "outbox_job_ids": sorted(job_ids),
                        },
                        created_at=now,
                    )
            return removed_listings + len(job_ids)

    def supersede_publish_attempts(
        self,
        sku_id: str,
        channel_code: ChannelCode,
        *,
        account_id: str = "default",
    ) -> int:
        """Remove stale non-active publish attempts so an operator can retry.

        Active listings are never touched. An in-flight publish is also preserved
        and reported to the caller because replacing it could create a duplicate.
        Failed, quarantined, pending, and orphaned draft publish records are safe
        to supersede from the product workspace.
        """
        with self.db.write_transaction() as conn:
            active = conn.execute(
                """
                SELECT 1 FROM channel_listings
                WHERE sku_id = ? AND channel_code = ? AND account_id = ?
                  AND listing_status = 'ACTIVE' LIMIT 1;
                """,
                (sku_id, channel_code.value, account_id),
            ).fetchone()
            if active is not None:
                return 0
            in_flight = conn.execute(
                """
                SELECT job_id FROM outbox_jobs
                WHERE sku_id = ? AND channel_code = ? AND account_id = ?
                  AND job_type = 'PUBLISH' AND status = 'IN_FLIGHT' LIMIT 1;
                """,
                (sku_id, channel_code.value, account_id),
            ).fetchone()
            if in_flight is not None:
                raise ValueError("해당 채널 상품 등록이 이미 진행 중입니다.")

            rows = conn.execute(
                """
                SELECT job_id, listing_id FROM outbox_jobs
                WHERE sku_id = ? AND channel_code = ? AND account_id = ?
                  AND job_type = 'PUBLISH'
                  AND status IN ('PENDING', 'FAILED', 'RECONCILE_REQUIRED', 'DEAD');
                """,
                (sku_id, channel_code.value, account_id),
            ).fetchall()
            job_ids = tuple(str(row["job_id"]) for row in rows)
            listing_ids = {
                str(row["listing_id"])
                for row in rows
                if row["listing_id"] is not None
            }
            if job_ids:
                placeholders = ", ".join("?" for _ in job_ids)
                conn.execute(
                    f"DELETE FROM outbox_jobs WHERE job_id IN ({placeholders});",
                    job_ids,
                )
            # Orphaned DRAFT/RECONCILE_REQUIRED rows from older app versions are
            # publish residue too. Keep delisted/sold history and other channels.
            listing_rows = conn.execute(
                """
                SELECT listing_id FROM channel_listings
                WHERE sku_id = ? AND channel_code = ? AND account_id = ?
                  AND listing_status IN ('DRAFT', 'RECONCILE_REQUIRED');
                """,
                (sku_id, channel_code.value, account_id),
            ).fetchall()
            listing_ids.update(str(row["listing_id"]) for row in listing_rows)
            removed = len(job_ids)
            for listing_id in listing_ids:
                cursor = conn.execute(
                    """
                    DELETE FROM channel_listings
                    WHERE listing_id = ? AND sku_id = ? AND channel_code = ?
                      AND account_id = ?
                      AND listing_status IN ('DRAFT', 'RECONCILE_REQUIRED');
                    """,
                    (listing_id, sku_id, channel_code.value, account_id),
                )
                removed += cursor.rowcount
            return removed

    @staticmethod
    def _fetch_sku_row(conn: sqlite3.Connection, sku_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM skus WHERE sku_id = ?;", (sku_id,)).fetchone()
        if row is None:
            raise SkuNotFoundError(f"SKU not found: {sku_id}")
        return cast(sqlite3.Row, row)

    # ------------------------------------------------------------- SKU media

    def add_media(
        self,
        *,
        sku_id: str,
        original_path: str,
        original_sha256: str,
        shot_type: ShotType = ShotType.ETC,
        media_role: MediaRole = MediaRole.ORIGINAL,
        sort_order: int = 0,
        studio_path: str | None = None,
        studio_sha256: str | None = None,
        phash_hex: str | None = None,
        local_ocr_text: str = "",
        rotation_degrees: int = 0,
        is_primary: bool = False,
        storage_tier: StorageTier = StorageTier.HOT_SSD,
        archive_pack_path: str | None = None,
        captured_at: str | None = None,
        archived_at: str | None = None,
        media_id: str | None = None,
    ) -> SkuMedia:
        """Insert a media row and optionally demote the previous primary asset."""
        assigned_id = media_id or generate_id("med")
        now_str = kst_now_iso()
        if rotation_degrees not in {0, 90, 180, 270}:
            raise ValueError("rotation_degrees must be one of 0, 90, 180, 270")

        with self.db.write_transaction() as conn:
            self._fetch_sku_row(conn, sku_id)
            try:
                conn.execute(
                    """
                    INSERT INTO sku_media (
                        media_id, sku_id, sort_order, shot_type, media_role,
                        original_path, original_sha256, studio_path, studio_sha256,
                        phash_hex, local_ocr_text, rotation_degrees, is_primary,
                        storage_tier, archive_pack_path, captured_at, archived_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        assigned_id,
                        sku_id,
                        sort_order,
                        shot_type.value,
                        media_role.value,
                        original_path,
                        original_sha256,
                        studio_path,
                        studio_sha256,
                        phash_hex,
                        local_ocr_text,
                        rotation_degrees,
                        int(is_primary),
                        storage_tier.value,
                        archive_pack_path,
                        captured_at,
                        archived_at,
                        now_str,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if "sku_media.sku_id, sku_media.media_role" in str(exc):
                    raise DuplicateMediaError(
                        f"Media digest already exists for {sku_id} "
                        f"({media_role.value}, {original_sha256})"
                    ) from exc
                raise
            if is_primary:
                conn.execute(
                    """
                    UPDATE sku_media
                    SET is_primary = 0
                    WHERE sku_id = ? AND media_id != ? AND is_primary = 1;
                    """,
                    (sku_id, assigned_id),
                )
            row = conn.execute(
                "SELECT * FROM sku_media WHERE media_id = ?;", (assigned_id,)
            ).fetchone()
            assert row is not None
            return row_to_sku_media(row)

    def get_media(self, media_id: str) -> SkuMedia | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM sku_media WHERE media_id = ?;", (media_id,)
            ).fetchone()
        return row_to_sku_media(row) if row is not None else None

    def list_media(self, sku_id: str) -> list[SkuMedia]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sku_media
                WHERE sku_id = ?
                ORDER BY is_primary DESC, sort_order ASC, media_id ASC;
                """,
                (sku_id,),
            ).fetchall()
        return sort_media_persisted(row_to_sku_media(row) for row in rows)

    def update_media(self, media_id: str, **fields: object) -> SkuMedia:
        assignments, values = _build_media_assignments(fields)
        with self.db.write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sku_media WHERE media_id = ?;", (media_id,)
            ).fetchone()
            if row is None:
                raise SkuNotFoundError(f"Media not found: {media_id}")
            if not assignments:
                return row_to_sku_media(row)

            columns_sql = ", ".join(f"{column} = ?" for column in assignments)
            conn.execute(
                f"UPDATE sku_media SET {columns_sql} WHERE media_id = ?;",
                (*values, media_id),
            )
            if bool(fields.get("is_primary")):
                conn.execute(
                    """
                    UPDATE sku_media
                    SET is_primary = 0
                    WHERE sku_id = ? AND media_id != ? AND is_primary = 1;
                    """,
                    (str(row["sku_id"]), media_id),
                )
            updated = conn.execute(
                "SELECT * FROM sku_media WHERE media_id = ?;", (media_id,)
            ).fetchone()
            assert updated is not None
            return row_to_sku_media(updated)

    def reorder_media(self, sku_id: str, media_ids: tuple[str, ...]) -> tuple[SkuMedia, ...]:
        """Persist a complete media order and make its first item representative."""
        if not media_ids or len(media_ids) != len(set(media_ids)):
            raise ValueError("사진 순서는 중복 없이 한 장 이상 지정해야 합니다.")
        with self.db.write_transaction() as conn:
            self._fetch_sku_row(conn, sku_id)
            rows = conn.execute(
                "SELECT media_id, is_primary FROM sku_media WHERE sku_id = ? "
                "ORDER BY sort_order ASC, media_id ASC;",
                (sku_id,),
            ).fetchall()
            existing_ids = {str(row["media_id"]) for row in rows}
            if set(media_ids) != existing_ids:
                raise ValueError("사진 순서에는 해당 상품의 모든 사진만 포함되어야 합니다.")
            changed = tuple(str(row["media_id"]) for row in rows) != media_ids or not any(
                str(row["media_id"]) == media_ids[0] and bool(row["is_primary"])
                for row in rows
            )
            conn.execute(
                "UPDATE sku_media SET is_primary = 0 WHERE sku_id = ?;", (sku_id,)
            )
            for sort_order, media_id in enumerate(media_ids):
                conn.execute(
                    "UPDATE sku_media SET sort_order = ?, is_primary = ? "
                    "WHERE media_id = ? AND sku_id = ?;",
                    (sort_order, int(sort_order == 0), media_id, sku_id),
                )
            if changed:
                self._mark_bunjang_sync_dirty_with_conn(conn, sku_id, ("images",))
            updated = conn.execute(
                "SELECT * FROM sku_media WHERE sku_id = ? "
                "ORDER BY is_primary DESC, sort_order ASC, media_id ASC;",
                (sku_id,),
            ).fetchall()
            return tuple(row_to_sku_media(row) for row in updated)

    def delete_media(self, media_id: str) -> bool:
        with self.db.write_transaction() as conn:
            target = conn.execute(
                "SELECT original_path, studio_path FROM sku_media WHERE media_id = ?;",
                (media_id,),
            ).fetchone()
            cursor = conn.execute(
                "DELETE FROM sku_media WHERE media_id = ?;", (media_id,)
            )
            if cursor.rowcount == 1 and target is not None:
                self._schedule_managed_media_cleanup(
                    tuple(
                        str(target[field]) if target[field] else None
                        for field in ("original_path", "studio_path")
                    )
                )
            return cursor.rowcount == 1

    def delete_media_and_reorder(
        self, sku_id: str, media_id: str
    ) -> tuple[SkuMedia, ...]:
        """Remove one media row, renumber the rest from 1, and keep a primary.

        Unreferenced files are cleaned after commit only when they reside below
        an OS-managed root; source folders are never modified.
        """
        with self.db.write_transaction() as conn:
            self._fetch_sku_row(conn, sku_id)
            target = conn.execute(
                "SELECT * FROM sku_media WHERE media_id = ? AND sku_id = ?;",
                (media_id, sku_id),
            ).fetchone()
            if target is None:
                raise SkuNotFoundError(f"Media not found for {sku_id}: {media_id}")
            self._schedule_managed_media_cleanup(
                tuple(
                    str(target[field]) if target[field] else None
                    for field in ("original_path", "studio_path")
                )
            )
            count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM sku_media WHERE sku_id = ?;", (sku_id,)
                ).fetchone()[0]
            )
            if count <= 1:
                raise ValueError("최소 1장의 사진이 필요합니다")
            conn.execute(
                "DELETE FROM sku_media WHERE media_id = ? AND sku_id = ?;",
                (media_id, sku_id),
            )
            remaining = conn.execute(
                """
                SELECT * FROM sku_media
                WHERE sku_id = ?
                ORDER BY is_primary DESC, sort_order ASC, media_id ASC;
                """,
                (sku_id,),
            ).fetchall()
            if remaining and not any(bool(row["is_primary"]) for row in remaining):
                conn.execute(
                    "UPDATE sku_media SET is_primary = 1 WHERE media_id = ?;",
                    (str(remaining[0]["media_id"]),),
                )
            for sort_order, row in enumerate(remaining, start=1):
                conn.execute(
                    "UPDATE sku_media SET sort_order = ? WHERE media_id = ?;",
                    (sort_order, str(row["media_id"])),
                )
            self._mark_bunjang_sync_dirty_with_conn(conn, sku_id, ("images",))
            updated = conn.execute(
                """
                SELECT * FROM sku_media
                WHERE sku_id = ?
                ORDER BY is_primary DESC, sort_order ASC, media_id ASC;
                """,
                (sku_id,),
            ).fetchall()
            return tuple(row_to_sku_media(row) for row in updated)

    def transfer_media(
        self,
        source_sku_id: str,
        target_sku_id: str,
        *,
        media_ids: tuple[str, ...] | None = None,
    ) -> tuple[SkuMedia, ...]:
        """Move existing media rows to another SKU without changing their identity."""
        if source_sku_id == target_sku_id:
            raise ValueError("원본과 대상 SKU가 같을 수 없습니다.")

        with self.db.write_transaction() as conn:
            self._fetch_sku_row(conn, source_sku_id)
            self._fetch_sku_row(conn, target_sku_id)
            if media_ids is None:
                rows = conn.execute(
                    """
                    SELECT * FROM sku_media
                    WHERE sku_id = ?
                    ORDER BY is_primary DESC, sort_order ASC, media_id ASC;
                    """,
                    (source_sku_id,),
                ).fetchall()
            else:
                if not media_ids:
                    raise ValueError("이동할 사진을 선택하세요.")
                placeholders = ", ".join("?" for _ in media_ids)
                rows = conn.execute(
                    f"""
                    SELECT * FROM sku_media
                    WHERE sku_id = ? AND media_id IN ({placeholders})
                    ORDER BY is_primary DESC, sort_order ASC, media_id ASC;
                    """,
                    (source_sku_id, *media_ids),
                ).fetchall()
                if len(rows) != len(set(media_ids)):
                    raise ValueError("선택한 사진 중 원본 SKU에 없는 사진이 있습니다.")
            if not rows:
                raise ValueError("이동할 사진이 없습니다.")

            target_rows = conn.execute(
                "SELECT * FROM sku_media WHERE sku_id = ?;", (target_sku_id,)
            ).fetchall()
            existing_keys = {
                (str(row["media_role"]), str(row["original_sha256"]))
                for row in target_rows
            }
            sort_order = max(
                (int(row["sort_order"]) for row in target_rows), default=-1
            ) + 1
            has_primary = any(bool(row["is_primary"]) for row in target_rows)
            moved: list[SkuMedia] = []

            for row in rows:
                key = (str(row["media_role"]), str(row["original_sha256"]))
                if key in existing_keys:
                    conn.execute(
                        "DELETE FROM sku_media WHERE media_id = ?;",
                        (str(row["media_id"]),),
                    )
                    continue
                make_primary = not has_primary and not moved
                conn.execute(
                    """
                    UPDATE sku_media
                    SET sku_id = ?, sort_order = ?, is_primary = ?
                    WHERE media_id = ?;
                    """,
                    (target_sku_id, sort_order, int(make_primary), str(row["media_id"])),
                )
                updated = conn.execute(
                    "SELECT * FROM sku_media WHERE media_id = ?;",
                    (str(row["media_id"]),),
                ).fetchone()
                assert updated is not None
                moved.append(row_to_sku_media(updated))
                existing_keys.add(key)
                sort_order += 1

            if not moved and media_ids is not None:
                # All selected assets already existed on the target; the source
                # duplicates were safely deduplicated above.
                return ()
            return tuple(moved)


def _build_sku_assignments(fields: Mapping[str, object]) -> tuple[list[str], list[object]]:
    assignments: list[str] = []
    values: list[object] = []
    for key, value in fields.items():
        if key in _TEXT_FIELDS:
            if not isinstance(value, str):
                raise TypeError(f"{key} must be a string")
            assignments.append(_TEXT_FIELDS[key])
            values.append(value)
        elif key in _NULLABLE_TEXT_FIELDS:
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{key} must be a string or None")
            assignments.append(_NULLABLE_TEXT_FIELDS[key])
            values.append(value)
        elif key in _ENUM_FIELDS:
            if value is None and key == "sold_channel":
                assignments.append(_ENUM_FIELDS[key])
                values.append(None)
            else:
                assignments.append(_ENUM_FIELDS[key])
                values.append(str(value))
        elif key in _MONEY_FIELDS:
            assignments.append(_MONEY_FIELDS[key])
            values.append(
                None
                if value is None and key == "final_sold_price"
                else _non_negative_int(value, field=key)
            )
        elif key in _TIME_FIELDS:
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{key} must be an ISO string or None")
            assignments.append(_TIME_FIELDS[key])
            values.append(value)
        elif key in _JSON_FIELDS:
            if not isinstance(value, Mapping):
                raise TypeError(f"{key} must be a mapping")
            assignments.append(_JSON_FIELDS[key])
            values.append(json.dumps(dict(value), ensure_ascii=False, sort_keys=True))
        else:
            raise ValueError(f"Unsupported SKU update field: {key}")
    return assignments, values


_MEDIA_ENUM_FIELDS: dict[str, str] = {
    "shot_type": "shot_type",
    "media_role": "media_role",
    "storage_tier": "storage_tier",
}
_MEDIA_TEXT_FIELDS: dict[str, str] = {
    "original_path": "original_path",
    "original_sha256": "original_sha256",
    "local_ocr_text": "local_ocr_text",
}
_MEDIA_NULLABLE_FIELDS: dict[str, str] = {
    "studio_path": "studio_path",
    "studio_sha256": "studio_sha256",
    "phash_hex": "phash_hex",
    "archive_pack_path": "archive_pack_path",
    "captured_at": "captured_at",
    "archived_at": "archived_at",
}
_MEDIA_INT_FIELDS: dict[str, str] = {
    "sort_order": "sort_order",
    "rotation_degrees": "rotation_degrees",
}


def _build_media_assignments(
    fields: Mapping[str, object],
) -> tuple[list[str], list[object]]:
    assignments: list[str] = []
    values: list[object] = []
    for key, value in fields.items():
        if key in _MEDIA_ENUM_FIELDS:
            assignments.append(_MEDIA_ENUM_FIELDS[key])
            values.append(str(value))
        elif key in _MEDIA_TEXT_FIELDS:
            if not isinstance(value, str):
                raise TypeError(f"{key} must be a string")
            assignments.append(_MEDIA_TEXT_FIELDS[key])
            values.append(value)
        elif key in _MEDIA_NULLABLE_FIELDS:
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{key} must be a string or None")
            assignments.append(_MEDIA_NULLABLE_FIELDS[key])
            values.append(value)
        elif key in _MEDIA_INT_FIELDS:
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{key} must be an integer")
            if key == "rotation_degrees" and value not in {0, 90, 180, 270}:
                raise ValueError("rotation_degrees must be one of 0, 90, 180, 270")
            assignments.append(_MEDIA_INT_FIELDS[key])
            values.append(value)
        elif key == "is_primary":
            assignments.append("is_primary")
            values.append(int(bool(value)))
        else:
            raise ValueError(f"Unsupported media update field: {key}")
    return assignments, values
