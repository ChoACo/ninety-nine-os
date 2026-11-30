"""``sqlite3.Row`` to typed domain-entity mappers."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from nnos.domain.entities import (
    BandRotation,
    ChannelListing,
    OutboxJob,
    SchedulerCheckpoint,
    Sku,
    SkuEvent,
    SkuMedia,
)
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    OutboxJobStatus,
    OutboxJobType,
    SchedulerTaskStatus,
    ShotType,
    SkuState,
    StorageTier,
)


def _optional_str(value: object) -> str | None:
    return str(value) if value is not None else None


def _json_dict(raw: object) -> dict[str, Any]:
    data: Any = json.loads(str(raw or "{}"))
    return data if isinstance(data, dict) else {}


def row_to_sku(row: sqlite3.Row) -> Sku:
    sold_channel = row["sold_channel"]
    return Sku(
        sku_id=str(row["sku_id"]),
        sku_code=str(row["sku_code"]),
        content_uid=str(row["content_uid"]),
        state=SkuState(str(row["state"])),
        lock_version=int(row["lock_version"]),
        title=str(row["title"]),
        seo_title=str(row["seo_title"]),
        brand=str(row["brand"]),
        size=str(row["size"]),
        category=str(row["category"]),
        gender_target=GenderTarget(str(row["gender_target"])),
        color=str(row["color"]),
        material=str(row["material"]),
        condition_grade=str(row["condition_grade"]),
        condition_notes=str(row["condition_notes"]),
        description=str(row["description"]),
        measurements=_json_dict(row["measurements_json"]),
        attributes=_json_dict(row["attributes_json"]),
        sourcing_cost_krw=int(row["sourcing_cost_krw"]),
        base_list_price_krw=int(row["base_list_price_krw"]),
        band_list_price_krw=int(row["band_list_price_krw"]),
        final_sold_price=(
            int(row["final_sold_price"]) if row["final_sold_price"] is not None else None
        ),
        sold_channel=(
            ChannelCode(str(sold_channel)) if sold_channel is not None else None
        ),
        sold_account_id=_optional_str(row["sold_account_id"]),
        sold_reference_url=_optional_str(row["sold_reference_url"]),
        sourced_at=str(row["sourced_at"]),
        first_listed_at=_optional_str(row["first_listed_at"]),
        sold_at=_optional_str(row["sold_at"]),
        liquidated_at=_optional_str(row["liquidated_at"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_sku_media(row: sqlite3.Row) -> SkuMedia:
    return SkuMedia(
        media_id=str(row["media_id"]),
        sku_id=str(row["sku_id"]),
        sort_order=int(row["sort_order"]),
        shot_type=ShotType(str(row["shot_type"])),
        media_role=MediaRole(str(row["media_role"])),
        original_path=str(row["original_path"]),
        original_sha256=str(row["original_sha256"]),
        studio_path=_optional_str(row["studio_path"]),
        studio_sha256=_optional_str(row["studio_sha256"]),
        phash_hex=_optional_str(row["phash_hex"]),
        local_ocr_text=str(row["local_ocr_text"]),
        rotation_degrees=int(row["rotation_degrees"]),
        is_primary=bool(row["is_primary"]),
        storage_tier=StorageTier(str(row["storage_tier"])),
        archive_pack_path=_optional_str(row["archive_pack_path"]),
        captured_at=_optional_str(row["captured_at"]),
        archived_at=_optional_str(row["archived_at"]),
        created_at=str(row["created_at"]),
    )


def row_to_listing(row: sqlite3.Row) -> ChannelListing:
    return ChannelListing(
        listing_id=str(row["listing_id"]),
        sku_id=str(row["sku_id"]),
        channel_code=ChannelCode(str(row["channel_code"])),
        account_id=str(row["account_id"]),
        remote_listing_id=_optional_str(row["remote_listing_id"]),
        remote_url=_optional_str(row["remote_url"]),
        listed_price_krw=int(row["listed_price_krw"]),
        listing_status=ListingStatus(str(row["listing_status"])),
        channel_payload=_json_dict(row["channel_payload_json"]),
        last_synced_at=_optional_str(row["last_synced_at"]),
        published_at=_optional_str(row["published_at"]),
        delisted_at=_optional_str(row["delisted_at"]),
        error_detail=str(row["error_detail"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_event(row: sqlite3.Row) -> SkuEvent:
    from_state = row["from_state"]
    return SkuEvent(
        event_seq=int(row["event_seq"]),
        event_id=str(row["event_id"]),
        sku_id=str(row["sku_id"]),
        from_state=SkuState(str(from_state)) if from_state is not None else None,
        to_state=SkuState(str(row["to_state"])),
        event_type=str(row["event_type"]),
        actor=str(row["actor"]),
        correlation_id=str(row["correlation_id"]),
        payload=_json_dict(row["payload_json"]),
        created_at=str(row["created_at"]),
    )


def row_to_outbox(row: sqlite3.Row) -> OutboxJob:
    return OutboxJob(
        job_id=str(row["job_id"]),
        idempotency_key=str(row["idempotency_key"]),
        job_type=OutboxJobType(str(row["job_type"])),
        priority=int(row["priority"]),
        sku_id=str(row["sku_id"]),
        listing_id=_optional_str(row["listing_id"]),
        channel_code=ChannelCode(str(row["channel_code"])),
        account_id=str(row["account_id"]),
        payload=_json_dict(row["payload_json"]),
        status=OutboxJobStatus(str(row["status"])),
        attempt_count=int(row["attempt_count"]),
        available_at=str(row["available_at"]),
        lease_expires_at=_optional_str(row["lease_expires_at"]),
        locked_by=_optional_str(row["locked_by"]),
        last_error=str(row["last_error"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_band_rotation(row: sqlite3.Row) -> BandRotation:
    return BandRotation(
        sku_id=str(row["sku_id"]),
        rotation_status=BandRotationStatus(str(row["rotation_status"])),
        next_account_slot=str(row["next_account_slot"]),
        exposure_count=int(row["exposure_count"]),
        first_posted_at=_optional_str(row["first_posted_at"]),
        last_posted_at=_optional_str(row["last_posted_at"]),
        cooldown_until_kst=_optional_str(row["cooldown_until_kst"]),
        expires_at_kst=_optional_str(row["expires_at_kst"]),
        band_body_text=str(row["band_body_text"]),
        highest_bid_krw=(
            int(row["highest_bid_krw"]) if row["highest_bid_krw"] is not None else None
        ),
        winning_bidder_name=_optional_str(row["winning_bidder_name"]),
        winning_comment_text=_optional_str(row["winning_comment_text"]),
        winning_post_url=_optional_str(row["winning_post_url"]),
        last_scanned_at=_optional_str(row["last_scanned_at"]),
        updated_at=str(row["updated_at"]),
    )


def row_to_checkpoint(row: sqlite3.Row) -> SchedulerCheckpoint:
    return SchedulerCheckpoint(
        task_key=str(row["task_key"]),
        last_planned_for_date=_optional_str(row["last_planned_for_date"]),
        last_started_at=_optional_str(row["last_started_at"]),
        last_succeeded_at=_optional_str(row["last_succeeded_at"]),
        last_wake_epoch_id=_optional_str(row["last_wake_epoch_id"]),
        status=SchedulerTaskStatus(str(row["status"])),
        detail=_json_dict(row["detail_json"]),
        updated_at=str(row["updated_at"]),
    )
