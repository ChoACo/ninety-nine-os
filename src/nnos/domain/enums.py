"""Pure domain enumerations (Layer 0 — zero external dependencies)."""

from __future__ import annotations

from enum import StrEnum


class SkuState(StrEnum):
    """Canonical SKU lifecycle states."""

    SOURCED = "SOURCED"
    PHOTOGRAPHED = "PHOTOGRAPHED"
    ANALYZED = "ANALYZED"
    # Compatibility name for inventory that is prepared and ready to be listed.
    # The persisted lifecycle has historically represented this phase as ANALYZED.
    READY = "ANALYZED"
    LISTED = "LISTED"
    ROTATING = "ROTATING"
    SOLD = "SOLD"
    LIQUIDATED = "LIQUIDATED"


TERMINAL_SKU_STATES: frozenset[SkuState] = frozenset(
    {SkuState.SOLD, SkuState.LIQUIDATED}
)
MARKET_EXPOSED_SKU_STATES: frozenset[SkuState] = frozenset(
    {SkuState.LISTED, SkuState.ROTATING}
)


class ChannelCode(StrEnum):
    """Supported Tier-1 (WebCDP) and Tier-2 (MobileADB) marketplace codes."""

    BUNJANG = "bunjang"
    FRUITS = "fruits"
    BAND = "band"
    KARROT = "karrot"
    CHARAN = "charan"
    JOONGNA = "joongna"
    STOREFRONT = "storefront"
    OFFLINE = "offline"
    OTHER = "other"


class ListingStatus(StrEnum):
    """Per-channel listing lifecycle state."""

    DRAFT = "DRAFT"
    RESERVED = "RESERVED"
    ACTIVE = "ACTIVE"
    DELIST_QUEUED = "DELIST_QUEUED"
    DELISTED = "DELISTED"
    SOLD_HERE = "SOLD_HERE"
    RECONCILE_REQUIRED = "RECONCILE_REQUIRED"


ACTIVE_LISTING_STATUSES: frozenset[ListingStatus] = frozenset(
    {ListingStatus.RESERVED, ListingStatus.ACTIVE}
)


class ShotType(StrEnum):
    """Normalized garment photography taxonomy."""

    FRONT = "FRONT"
    BACK = "BACK"
    UPPER = "UPPER"
    DETAIL = "DETAIL"
    DEFECT = "DEFECT"
    TAG = "TAG"
    CARE_LABEL = "CARE_LABEL"
    ETC = "ETC"
    UNKNOWN = "UNKNOWN"


class MediaRole(StrEnum):
    """Distinguishes raw camera captures from local GPU studio derivatives."""

    ORIGINAL = "ORIGINAL"
    STUDIO_SHADOW = "STUDIO_SHADOW"
    STUDIO_VTON = "STUDIO_VTON"


class StorageTier(StrEnum):
    """SSD lifecycle tier for 30-day post-terminal cold archiving."""

    HOT_SSD = "HOT_SSD"
    COLD_ARCHIVED = "COLD_ARCHIVED"
    PURGED_VECTOR_KEPT = "PURGED_VECTOR_KEPT"


class GenderTarget(StrEnum):
    """Normalized garment target audience."""

    MEN = "MEN"
    WOMEN = "WOMEN"
    KIDS = "KIDS"
    UNISEX = "UNISEX"


class BudgetBucket(StrEnum):
    """Weekly $10 ($5 intake + $5 ops) OpenRouter cost buckets."""

    INTAKE = "intake"
    OPS = "ops"


class BudgetMode(StrEnum):
    """BudgetGovernor execution policy mode."""

    CACHE_HIT = "CACHE_HIT"
    NORMAL = "NORMAL"
    DEGRADED_80 = "DEGRADED_80"
    BLOCKED_100 = "BLOCKED_100"


class SettlementStatus(StrEnum):
    """Pre-flight reservation lifecycle in api_usage_log."""

    RESERVED = "RESERVED"
    SETTLED = "SETTLED"
    RELEASED = "RELEASED"


class BandRotationStatus(StrEnum):
    """Naver Band 2-account, 14-day rotation state."""

    ELIGIBLE = "ELIGIBLE"
    SCHEDULED = "SCHEDULED"
    SOLD = "SOLD"
    EXPIRED_14D = "EXPIRED_14D"
    PAUSED = "PAUSED"


class OutboxJobType(StrEnum):
    """Transactional outbox command types."""

    PUBLISH = "PUBLISH"
    UPDATE_PRICE = "UPDATE_PRICE"
    DELIST = "DELIST"
    LIQUIDATE_DELIST = "LIQUIDATE_DELIST"


class OutboxJobStatus(StrEnum):
    """Transactional outbox dispatch status."""

    PENDING = "PENDING"
    IN_FLIGHT = "IN_FLIGHT"
    DONE = "DONE"
    FAILED = "FAILED"
    RECONCILE_REQUIRED = "RECONCILE_REQUIRED"
    DEAD = "DEAD"


class SchedulerTaskStatus(StrEnum):
    """WakeCatchUpScheduler checkpoint execution states."""

    IDLE = "IDLE"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    INTERRUPTED_BY_SLEEP = "INTERRUPTED_BY_SLEEP"
    FAILED = "FAILED"
