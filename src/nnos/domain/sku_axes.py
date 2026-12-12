"""Four-axis SKU status projected from immutable ledger snapshots.

The ledger keeps one canonical :class:`~nnos.domain.enums.SkuState` plus
per-channel listings and sale fields.  This module projects that data into four
independent axes without adding a database migration:

1. product preparation,
2. per-channel exposure,
3. actual sale/settlement,
4. exception and warning flags.

Every function here is pure: it reads the supplied ``Sku`` / ``ChannelListing``
snapshots and never opens a repository, clock, or UI handle.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from nnos.domain.entities import ChannelListing, Sku
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState


class PreparationAxis(StrEnum):
    """How far one SKU has progressed toward channel-ready listing copy."""

    PHOTOGRAPHED = "PHOTOGRAPHED"
    STUDIO_READY = "STUDIO_READY"
    AI_ANALYZED = "AI_ANALYZED"
    LISTING_READY = "LISTING_READY"


class ChannelExposureState(StrEnum):
    """Independent exposure state for one channel and one SKU."""

    UNLISTED = "UNLISTED"
    QUEUED = "QUEUED"
    ACTIVE = "ACTIVE"
    HIDDEN = "HIDDEN"
    SOLD_HERE = "SOLD_HERE"
    REMOVED = "REMOVED"


class SaleSettlementAxis(StrEnum):
    """Actual commercial outcome, independent from channel exposure."""

    UNSOLD = "UNSOLD"
    BID_CANDIDATE = "BID_CANDIDATE"
    SOLD_PENDING_PAYMENT = "SOLD_PENDING_PAYMENT"
    PAID_CONFIRMED = "PAID_CONFIRMED"
    CANCELLED_RESTOCKED = "CANCELLED_RESTOCKED"


class ExceptionAlertFlag(StrEnum):
    """Cross-axis contradictions that need an operator decision."""

    BAND_SOLD_BUNJANG_VISIBLE = "BAND_SOLD_BUNJANG_VISIBLE"
    BUNJANG_HIDDEN_WITHOUT_SALE = "BUNJANG_HIDDEN_WITHOUT_SALE"
    DOUBLE_SALE_RISK = "DOUBLE_SALE_RISK"
    SYNC_DRIFT = "SYNC_DRIFT"


_SOLD_SETTLEMENTS = frozenset(
    {
        SaleSettlementAxis.SOLD_PENDING_PAYMENT,
        SaleSettlementAxis.PAID_CONFIRMED,
    }
)
_EXPOSURE_PRECEDENCE = {
    ChannelExposureState.UNLISTED: 0,
    ChannelExposureState.REMOVED: 1,
    ChannelExposureState.QUEUED: 2,
    ChannelExposureState.HIDDEN: 3,
    ChannelExposureState.ACTIVE: 4,
    ChannelExposureState.SOLD_HERE: 5,
}
_PREPARATION_LABELS = {
    PreparationAxis.PHOTOGRAPHED: "촬영",
    PreparationAxis.STUDIO_READY: "스튜디오",
    PreparationAxis.AI_ANALYZED: "AI분석",
    PreparationAxis.LISTING_READY: "리스팅",
}
_SALE_LABELS = {
    SaleSettlementAxis.UNSOLD: "판매중",
    SaleSettlementAxis.BID_CANDIDATE: "입찰 후보",
    SaleSettlementAxis.SOLD_PENDING_PAYMENT: "판매완료·입금대기",
    SaleSettlementAxis.PAID_CONFIRMED: "정산완료",
    SaleSettlementAxis.CANCELLED_RESTOCKED: "취소·재고복구",
}
_CHANNEL_LABELS = {
    ChannelCode.BUNJANG: "번장",
    ChannelCode.BAND: "밴드",
    ChannelCode.FRUITS: "후르츠",
    ChannelCode.KARROT: "당근",
    ChannelCode.CHARAN: "차란",
    ChannelCode.JOONGNA: "중고나라",
}
_TRUE_TEXT = frozenset({"1", "true", "yes", "on", "y", "예", "숨김"})


def _truthy(value: object) -> bool:
    if value is True:
        return True
    if value is False or value is None:
        return False
    if isinstance(value, str):
        return value.strip().casefold() in _TRUE_TEXT
    if isinstance(value, (int, float)):
        return value != 0
    return False


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _coerce_enum(enum_type: type[StrEnum], value: object) -> StrEnum | None:
    if isinstance(value, enum_type):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    normalized = text.upper().replace("-", "_").replace(" ", "_")
    try:
        return enum_type(normalized)
    except ValueError:
        return None


def _preparation_axis(sku: Sku, attributes: Mapping[str, object]) -> PreparationAxis:
    explicit = _coerce_enum(
        PreparationAxis,
        attributes.get("preparation_axis") or attributes.get("preparation_state"),
    )
    if isinstance(explicit, PreparationAxis):
        return explicit

    if sku.state in {
        SkuState.LISTED,
        SkuState.ROTATING,
        SkuState.SOLD,
        SkuState.LIQUIDATED,
    }:
        return PreparationAxis.LISTING_READY
    if sku.state is SkuState.ANALYZED:
        return PreparationAxis.AI_ANALYZED

    studio_ready = any(
        _truthy(attributes.get(key))
        for key in (
            "studio_ready",
            "studio_rendered",
            "studio_shadow",
            "studio_vton",
            "studio_path",
            "studio_paths",
        )
    )
    if sku.state is SkuState.PHOTOGRAPHED:
        return (
            PreparationAxis.STUDIO_READY
            if studio_ready
            else PreparationAxis.PHOTOGRAPHED
        )

    ai_analyzed = _truthy(attributes.get("ai_analyzed")) or any(
        isinstance(attributes.get(key), Mapping) and bool(attributes.get(key))
        for key in (
            "ai_analysis",
            "market_analysis",
            "analysis",
            "price_analysis",
            "pricing",
        )
    )
    if ai_analyzed:
        return PreparationAxis.AI_ANALYZED
    if _truthy(attributes.get("listing_ready")) or str(
        attributes.get("bunjang_pid") or ""
    ).strip():
        return PreparationAxis.LISTING_READY
    return (
        PreparationAxis.STUDIO_READY
        if studio_ready
        else PreparationAxis.PHOTOGRAPHED
    )


def _listing_exposure(
    listing: ChannelListing,
    *,
    bunjang_hidden: bool,
    payload_hidden: bool,
) -> ChannelExposureState:
    status = listing.listing_status
    if status is ListingStatus.SOLD_HERE:
        return ChannelExposureState.SOLD_HERE
    if status is ListingStatus.RECONCILE_REQUIRED:
        return ChannelExposureState.HIDDEN
    if listing.channel_code is ChannelCode.BUNJANG and (
        bunjang_hidden or payload_hidden
    ):
        return ChannelExposureState.HIDDEN
    if status is ListingStatus.DELISTED:
        return ChannelExposureState.REMOVED
    if status is ListingStatus.DRAFT:
        return ChannelExposureState.QUEUED
    if status is ListingStatus.RESERVED:
        return (
            ChannelExposureState.ACTIVE
            if str(listing.remote_listing_id or "").strip()
            else ChannelExposureState.QUEUED
        )
    if status is ListingStatus.ACTIVE:
        return ChannelExposureState.ACTIVE
    if status is ListingStatus.DELIST_QUEUED:
        return ChannelExposureState.QUEUED
    return ChannelExposureState.UNLISTED


def _channel_exposure(
    sku: Sku,
    listings: Sequence[ChannelListing],
    attributes: Mapping[str, object],
) -> tuple[dict[ChannelCode, ChannelExposureState], bool]:
    exposure = {channel: ChannelExposureState.UNLISTED for channel in ChannelCode}
    bunjang_hidden = _truthy(attributes.get("bunjang_hidden"))
    hidden_attr = bunjang_hidden
    if bunjang_hidden:
        exposure[ChannelCode.BUNJANG] = ChannelExposureState.HIDDEN

    raw_active_bunjang = False
    reconcile_required = False
    for listing in listings:
        payload_hidden = _truthy(
            _mapping(listing.channel_payload).get("bunjang_hidden")
        )
        if (
            listing.channel_code is ChannelCode.BUNJANG
            and listing.listing_status is ListingStatus.ACTIVE
        ):
            raw_active_bunjang = True
        if listing.listing_status is ListingStatus.RECONCILE_REQUIRED:
            reconcile_required = True
        state = _listing_exposure(
            listing,
            bunjang_hidden=bunjang_hidden,
            payload_hidden=payload_hidden,
        )
        current = exposure.get(listing.channel_code, ChannelExposureState.UNLISTED)
        if _EXPOSURE_PRECEDENCE[state] > _EXPOSURE_PRECEDENCE[current]:
            exposure[listing.channel_code] = state

    drift = reconcile_required or (hidden_attr and raw_active_bunjang)
    return exposure, drift


def _sale_settlement(
    sku: Sku,
    attributes: Mapping[str, object],
    *,
    band_sold_confirmed: bool,
    payment_confirmed: bool,
    cancelled_restocked: bool,
    bid_candidate: bool,
) -> SaleSettlementAxis:
    band_sale = _mapping(attributes.get("band_sale"))
    settlement = _mapping(attributes.get("settlement"))
    explicit = _coerce_enum(
        SaleSettlementAxis,
        attributes.get("sale_settlement")
        or attributes.get("sale_settlement_axis")
        or attributes.get("sale_status"),
    )

    cancelled = (
        cancelled_restocked
        or (
            sku.state is not SkuState.SOLD
            and isinstance(attributes.get("last_sale_reversal"), Mapping)
            and bool(attributes.get("last_sale_reversal"))
        )
        or _truthy(attributes.get("cancelled_restocked"))
        or _truthy(attributes.get("cancel_restocked"))
        or _truthy(attributes.get("sale_cancelled"))
        or _truthy(attributes.get("noshow_cancelled"))
        or _truthy(attributes.get("no_show_cancelled"))
        or _truthy(settlement.get("cancelled"))
    )
    if cancelled or explicit is SaleSettlementAxis.CANCELLED_RESTOCKED:
        return SaleSettlementAxis.CANCELLED_RESTOCKED

    settlement_status = str(
        attributes.get("settlement_status")
        or attributes.get("payment_status")
        or settlement.get("status")
        or ""
    ).strip().upper()
    paid = (
        payment_confirmed
        or _truthy(attributes.get("payment_confirmed"))
        or _truthy(attributes.get("paid_confirmed"))
        or _truthy(attributes.get("paid"))
        or settlement_status in {"PAID", "PAID_CONFIRMED", "SETTLED", "정산완료"}
        or explicit is SaleSettlementAxis.PAID_CONFIRMED
    )
    if paid:
        return SaleSettlementAxis.PAID_CONFIRMED

    sold = (
        band_sold_confirmed
        or _truthy(attributes.get("band_sold_confirmed"))
        or _truthy(attributes.get("band_sold"))
        or _truthy(attributes.get("sold_confirmed"))
        or _truthy(band_sale.get("confirmed"))
        or sku.state is SkuState.SOLD
        or (sku.final_sold_price is not None and int(sku.final_sold_price or 0) > 0)
    )
    if sold:
        return SaleSettlementAxis.SOLD_PENDING_PAYMENT

    status_label = str(
        attributes.get("sale_status") or attributes.get("status_label") or ""
    ).strip()
    bid = (
        bid_candidate
        or _truthy(attributes.get("bid_candidate"))
        or _truthy(attributes.get("is_bid_candidate"))
        or status_label in {"입찰 후보", "BID_CANDIDATE"}
        or explicit is SaleSettlementAxis.BID_CANDIDATE
    )
    if bid:
        return SaleSettlementAxis.BID_CANDIDATE
    if isinstance(explicit, SaleSettlementAxis):
        return explicit
    return SaleSettlementAxis.UNSOLD


def _exception_flags(
    sku: Sku,
    attributes: Mapping[str, object],
    exposure: Mapping[ChannelCode, ChannelExposureState],
    sale: SaleSettlementAxis,
    *,
    band_sold_confirmed: bool,
    drift: bool,
) -> frozenset[ExceptionAlertFlag]:
    flags: set[ExceptionAlertFlag] = set()
    if attributes.get("double_sale_warning") is True:
        flags.add(ExceptionAlertFlag.DOUBLE_SALE_RISK)
    band_sale = _mapping(attributes.get("band_sale"))
    band_sold = (
        sale in _SOLD_SETTLEMENTS
        and (
            band_sold_confirmed
            or _truthy(attributes.get("band_sold_confirmed"))
            or _truthy(attributes.get("band_sold"))
            or _truthy(band_sale.get("confirmed"))
            or sku.sold_channel is ChannelCode.BAND
            or exposure.get(ChannelCode.BAND) is ChannelExposureState.SOLD_HERE
        )
    )
    bunjang_state = exposure.get(ChannelCode.BUNJANG)
    if band_sold and bunjang_state is ChannelExposureState.ACTIVE:
        flags.add(ExceptionAlertFlag.BAND_SOLD_BUNJANG_VISIBLE)
    if (
        bunjang_state is ChannelExposureState.HIDDEN
        and sale not in _SOLD_SETTLEMENTS
    ):
        flags.add(ExceptionAlertFlag.BUNJANG_HIDDEN_WITHOUT_SALE)

    sold_channels = {
        channel
        for channel, state in exposure.items()
        if state is ChannelExposureState.SOLD_HERE
    }
    if len(sold_channels) > 1:
        flags.add(ExceptionAlertFlag.DOUBLE_SALE_RISK)
    elif sale in _SOLD_SETTLEMENTS and sku.sold_channel is not None:
        if any(
            channel is not sku.sold_channel
            and state is ChannelExposureState.SOLD_HERE
            for channel, state in exposure.items()
        ):
            flags.add(ExceptionAlertFlag.DOUBLE_SALE_RISK)

    sync_drift = (
        drift
        or _truthy(attributes.get("bunjang_sync_dirty"))
        or _truthy(attributes.get("sync_drift"))
        or bool(attributes.get("bunjang_dirty_fields"))
    )
    if sync_drift:
        flags.add(ExceptionAlertFlag.SYNC_DRIFT)
    return frozenset(flags)


@dataclass(frozen=True, slots=True)
class SkuFourAxisStatus:
    """One SKU's four independent status axes plus derived operator helpers."""

    preparation: PreparationAxis
    channel_exposure: Mapping[ChannelCode, ChannelExposureState]
    sale_settlement: SaleSettlementAxis
    exception_flags: frozenset[ExceptionAlertFlag] = frozenset()

    @property
    def has_exception(self) -> bool:
        return bool(self.exception_flags)

    @property
    def is_available_for_sale(self) -> bool:
        if self.sale_settlement in _SOLD_SETTLEMENTS:
            return False
        return ExceptionAlertFlag.DOUBLE_SALE_RISK not in self.exception_flags

    @property
    def summary_label(self) -> str:
        active_channels = [
            _CHANNEL_LABELS.get(channel, channel.value)
            for channel, state in self.channel_exposure.items()
            if state is ChannelExposureState.ACTIVE
        ]
        exposure_label = "/".join(active_channels) if active_channels else "노출없음"
        label = (
            f"{_PREPARATION_LABELS[self.preparation]} · {exposure_label} · "
            f"{_SALE_LABELS[self.sale_settlement]}"
        )
        if self.exception_flags:
            label += f" · 예외 {len(self.exception_flags)}"
        return label


def compute_sku_four_axis_status(
    sku: Sku,
    channel_listings: Sequence[ChannelListing] | None = None,
    *,
    listings: Sequence[ChannelListing] | None = None,
    band_sold_confirmed: bool = False,
    payment_confirmed: bool = False,
    cancelled_restocked: bool = False,
    bid_candidate: bool = False,
) -> SkuFourAxisStatus:
    """Project ledger snapshots into the four independent SKU status axes.

    ``listings`` is accepted as an explicit keyword alias so callers can pass
    either ``channel_listings`` or ``listings`` without changing behaviour.
    All interpretation flags are optional; existing ledger fields such as
    ``SkuState``, ``ChannelListing.listing_status`` and ``bunjang_hidden`` are
    enough for the common path.
    """
    attributes = sku.attributes if isinstance(sku.attributes, Mapping) else {}
    snapshots = tuple(listings if listings is not None else channel_listings or ())
    exposure, drift = _channel_exposure(sku, snapshots, attributes)
    sale = _sale_settlement(
        sku,
        attributes,
        band_sold_confirmed=band_sold_confirmed,
        payment_confirmed=payment_confirmed,
        cancelled_restocked=cancelled_restocked,
        bid_candidate=bid_candidate,
    )
    flags = _exception_flags(
        sku,
        attributes,
        exposure,
        sale,
        band_sold_confirmed=band_sold_confirmed,
        drift=drift,
    )
    return SkuFourAxisStatus(
        preparation=_preparation_axis(sku, attributes),
        channel_exposure=exposure,
        sale_settlement=sale,
        exception_flags=flags,
    )


__all__ = [
    "ChannelExposureState",
    "ExceptionAlertFlag",
    "PreparationAxis",
    "SaleSettlementAxis",
    "SkuFourAxisStatus",
    "compute_sku_four_axis_status",
]
