"""Pure domain entities, commands, and KST/ID utilities (Layer 0)."""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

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

KST = timezone(timedelta(hours=9), name="KST")

# Priority constants for Outbox dispatcher (lower integer = higher urgency)
PRIORITY_CROSS_CHANNEL_DELIST: int = 10
PRIORITY_LIQUIDATE_DELIST: int = 20
PRIORITY_UPDATE_PRICE: int = 50
PRIORITY_PUBLISH: int = 100


def kst_now() -> datetime:
    """Return timezone-aware current KST datetime."""
    return datetime.now(KST)


def kst_now_iso() -> str:
    """Return ISO-8601 string in KST (+09:00)."""
    return kst_now().isoformat(timespec="milliseconds")


def kst_week_key(when: datetime | None = None) -> str:
    """Return ISO week key anchored to KST Monday 00:00 (e.g. '2026-W49')."""
    target = when.astimezone(KST) if when is not None else kst_now()
    iso_year, iso_week, _ = target.isocalendar()
    return f"{iso_year:04d}-W{iso_week:02d}"


def generate_id(prefix: str = "") -> str:
    """Generate a time-sortable, collision-resistant identifier."""
    epoch_ms = int(time.time() * 1000)
    rand_hex = secrets.token_hex(8)
    core = f"{epoch_ms:012x}{rand_hex}"
    return f"{prefix}_{core}" if prefix else core


@dataclass(frozen=True, slots=True)
class Sku:
    """Immutable snapshot of a master SKU record from the SSOT ledger."""

    sku_id: str
    sku_code: str
    content_uid: str
    state: SkuState
    lock_version: int = 1
    title: str = ""
    seo_title: str = ""
    brand: str = ""
    size: str = "Free"
    category: str = "기타"
    gender_target: GenderTarget = GenderTarget.MEN
    color: str = ""
    material: str = ""
    condition_grade: str = "사용감 적음"
    condition_notes: str = ""
    description: str = ""
    measurements: dict[str, Any] = field(default_factory=dict)
    attributes: dict[str, Any] = field(default_factory=dict)
    sourcing_cost_krw: int = 0
    base_list_price_krw: int = 0
    band_list_price_krw: int = 0
    final_sold_price: int | None = None
    sold_channel: ChannelCode | None = None
    sold_account_id: str | None = None
    sold_reference_url: str | None = None
    sourced_at: str = ""
    first_listed_at: str | None = None
    sold_at: str | None = None
    liquidated_at: str | None = None
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class SkuMedia:
    """Media asset row associated with a SKU."""

    media_id: str
    sku_id: str
    sort_order: int
    shot_type: ShotType
    original_path: str
    original_sha256: str
    media_role: MediaRole = MediaRole.ORIGINAL
    studio_path: str | None = None
    studio_sha256: str | None = None
    phash_hex: str | None = None
    local_ocr_text: str = ""
    rotation_degrees: int = 0
    is_primary: bool = False
    storage_tier: StorageTier = StorageTier.HOT_SSD
    archive_pack_path: str | None = None
    captured_at: str | None = None
    archived_at: str | None = None
    created_at: str = ""


@dataclass(frozen=True, slots=True)
class ChannelListing:
    """Marketplace listing state for a SKU on a specific channel + account."""

    listing_id: str
    sku_id: str
    channel_code: ChannelCode
    account_id: str
    listed_price_krw: int
    listing_status: ListingStatus
    remote_listing_id: str | None = None
    remote_url: str | None = None
    channel_payload: dict[str, Any] = field(default_factory=dict)
    last_synced_at: str | None = None
    published_at: str | None = None
    delisted_at: str | None = None
    error_detail: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class SkuEvent:
    """Immutable append-only event record."""

    event_seq: int
    event_id: str
    sku_id: str
    from_state: SkuState | None
    to_state: SkuState
    event_type: str
    actor: str
    correlation_id: str
    payload: dict[str, Any]
    created_at: str


@dataclass(frozen=True, slots=True)
class OutboxJob:
    """Persistent transactional outbox command."""

    job_id: str
    idempotency_key: str
    job_type: OutboxJobType
    priority: int
    sku_id: str
    listing_id: str | None
    channel_code: ChannelCode
    account_id: str
    payload: dict[str, Any]
    status: OutboxJobStatus
    attempt_count: int = 0
    available_at: str = ""
    lease_expires_at: str | None = None
    locked_by: str | None = None
    last_error: str = ""
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class SoldTransitionCommand:
    """Command to lock a SKU as SOLD and enqueue cross-channel delist jobs."""

    sku_id: str
    sold_channel: ChannelCode
    final_sold_price: int
    actor: str
    sold_account_id: str = "default"
    winning_listing_id: str | None = None
    sold_reference_url: str | None = None
    price_source: str = "HIGHEST_BID"
    winning_bidder_name: str = ""
    winning_comment_text: str = ""
    correlation_id: str | None = None
    sold_at: str | None = None


@dataclass(frozen=True, slots=True)
class LiquidateTransitionCommand:
    """Command to transition an expired/unsold SKU to LIQUIDATED and delist everywhere."""

    sku_id: str
    actor: str
    reason: str
    correlation_id: str | None = None
    liquidated_at: str | None = None


@dataclass(frozen=True, slots=True)
class CrossChannelLockResult:
    """Outcome of an atomic SOLD or LIQUIDATED cross-channel lock transaction."""

    sku: Sku
    correlation_id: str
    delist_queued_listing_ids: tuple[str, ...]
    enqueued_outbox_job_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BandRotation:
    """Naver Band two-account, 14-day rotation and highest-bid state."""

    sku_id: str
    rotation_status: BandRotationStatus = BandRotationStatus.ELIGIBLE
    next_account_slot: str = "default"
    exposure_count: int = 0
    first_posted_at: str | None = None
    last_posted_at: str | None = None
    cooldown_until_kst: str | None = None
    expires_at_kst: str | None = None
    band_body_text: str = ""
    highest_bid_krw: int | None = None
    winning_bidder_name: str | None = None
    winning_comment_text: str | None = None
    winning_post_url: str | None = None
    last_scanned_at: str | None = None
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class SchedulerCheckpoint:
    """Sleep-resilient wake/catch-up scheduler checkpoint."""

    task_key: str
    status: SchedulerTaskStatus = SchedulerTaskStatus.IDLE
    last_planned_for_date: str | None = None
    last_started_at: str | None = None
    last_succeeded_at: str | None = None
    last_wake_epoch_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    updated_at: str = ""
