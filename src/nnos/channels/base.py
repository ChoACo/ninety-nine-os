"""ChannelAdapter contract and fail-closed marketplace DTOs (Layer 3).

Enforces the core v2.1 marketplace invariants across both WebCDP (Bunjang, Fruits, Band)
and MobileADB (Karrot, Charan, Joongna) adapters:
1. All KRW prices (``price_krw``, ``final_sold_price_krw``, ``updated_price_krw``) must be
   non-negative Python ``int`` values — floating-point values are rejected.
2. Fail-Closed automation: ``succeeded=True`` requires ``verified=True`` and
   ``reconcile_required=False``; unverified submissions must be quarantined via
   ``reconcile_required=True`` / ``ListingStatus.RECONCILE_REQUIRED`` rather than auto-retried.
3. Zero peer-adapter coupling: adapters depend only on ``nnos.domain`` and ``nnos.transports``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nnos.domain.entities import ChannelListing, Sku, kst_now_iso
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.transports.base import ForensicBundle, Transport, TransportHealth, TransportKind


def _validate_krw_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer KRW amount, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0 KRW, got {value}")
    return value


@dataclass(frozen=True, slots=True)
class PublishRequest:
    """Command payload instructing a ``ChannelAdapter`` to publish or schedule a SKU."""

    sku: Sku
    channel_code: ChannelCode
    account_id: str
    price_krw: int
    media_paths: tuple[Path, ...]
    idempotency_key: str
    scheduled_for_kst: str | None = None
    title_override: str | None = None
    body_override: str | None = None
    extra_payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _ = _validate_krw_int(self.price_krw, "price_krw")
        if not self.account_id.strip():
            raise ValueError("PublishRequest.account_id must be non-empty")
        if not self.idempotency_key.strip():
            raise ValueError("PublishRequest.idempotency_key must be non-empty")


@dataclass(frozen=True, slots=True)
class PublishOutcome:
    """Fail-closed result of a marketplace ``publish`` attempt."""

    succeeded: bool
    verified: bool
    listing_status: ListingStatus
    remote_listing_id: str | None = None
    remote_url: str | None = None
    reconcile_required: bool = False
    published_at: str | None = None
    channel_payload: dict[str, Any] = field(default_factory=dict)
    error_detail: str = ""
    forensic_bundle: ForensicBundle | None = None

    def __post_init__(self) -> None:
        if self.succeeded and not self.verified:
            raise ValueError(
                "Fail-closed violation: PublishOutcome cannot be succeeded=True when verified=False"
            )
        if self.succeeded and self.reconcile_required:
            raise ValueError(
                "PublishOutcome cannot be both succeeded=True and reconcile_required=True"
            )
        if self.listing_status == ListingStatus.RECONCILE_REQUIRED and not self.reconcile_required:
            raise ValueError(
                "listing_status=RECONCILE_REQUIRED requires reconcile_required=True"
            )

    @classmethod
    def verified_active(
        cls,
        *,
        remote_listing_id: str,
        remote_url: str | None = None,
        published_at: str | None = None,
        channel_payload: dict[str, Any] | None = None,
    ) -> PublishOutcome:
        """Construct a verified immediate ``ACTIVE`` publish outcome."""
        return cls(
            succeeded=True,
            verified=True,
            listing_status=ListingStatus.ACTIVE,
            remote_listing_id=remote_listing_id,
            remote_url=remote_url,
            reconcile_required=False,
            published_at=published_at or kst_now_iso(),
            channel_payload=dict(channel_payload) if channel_payload is not None else {},
        )

    @classmethod
    def verified_reserved(
        cls,
        *,
        remote_listing_id: str,
        remote_url: str | None = None,
        published_at: str | None = None,
        channel_payload: dict[str, Any] | None = None,
    ) -> PublishOutcome:
        """Construct a verified scheduled ``RESERVED`` publish outcome (e.g. Band 10:00 KST)."""
        return cls(
            succeeded=True,
            verified=True,
            listing_status=ListingStatus.RESERVED,
            remote_listing_id=remote_listing_id,
            remote_url=remote_url,
            reconcile_required=False,
            published_at=published_at or kst_now_iso(),
            channel_payload=dict(channel_payload) if channel_payload is not None else {},
        )

    @classmethod
    def quarantine_reconcile(
        cls,
        *,
        error_detail: str,
        forensic_bundle: ForensicBundle | None = None,
        channel_payload: dict[str, Any] | None = None,
    ) -> PublishOutcome:
        """Quarantine an ambiguous/interrupted submission into ``RECONCILE_REQUIRED``."""
        return cls(
            succeeded=False,
            verified=False,
            listing_status=ListingStatus.RECONCILE_REQUIRED,
            reconcile_required=True,
            error_detail=error_detail,
            forensic_bundle=forensic_bundle,
            channel_payload=dict(channel_payload) if channel_payload is not None else {},
        )


@dataclass(frozen=True, slots=True)
class SoldSignal:
    """Verified sale signal observed during ``ChannelAdapter.sync_sold()``."""

    channel_code: ChannelCode
    account_id: str
    remote_listing_id: str
    final_sold_price_krw: int
    sku_id: str | None = None
    sku_code: str | None = None
    content_uid: str | None = None
    remote_url: str | None = None
    price_source: str = "LISTED_PRICE"
    winning_bidder_name: str = ""
    winning_comment_text: str = ""
    detected_at: str = field(default_factory=kst_now_iso)
    raw_metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _ = _validate_krw_int(self.final_sold_price_krw, "final_sold_price_krw")
        if not self.account_id.strip():
            raise ValueError("SoldSignal.account_id must be non-empty")
        if not self.remote_listing_id.strip():
            raise ValueError("SoldSignal.remote_listing_id must be non-empty")


@dataclass(frozen=True, slots=True)
class MutationOutcome:
    """Fail-closed result of a marketplace ``update_price`` or ``delist`` operation."""

    succeeded: bool
    verified: bool
    reconcile_required: bool = False
    remote_listing_id: str | None = None
    updated_price_krw: int | None = None
    mutated_at: str = field(default_factory=kst_now_iso)
    detail: str = ""
    error_detail: str = ""
    forensic_bundle: ForensicBundle | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.succeeded and not self.verified:
            raise ValueError(
                "Fail-closed violation: MutationOutcome cannot be "
                "succeeded=True when verified=False"
            )
        if self.succeeded and self.reconcile_required:
            raise ValueError(
                "MutationOutcome cannot be both succeeded=True and reconcile_required=True"
            )
        if self.updated_price_krw is not None:
            _ = _validate_krw_int(self.updated_price_krw, "updated_price_krw")

    @classmethod
    def verified_ok(
        cls,
        *,
        remote_listing_id: str | None = None,
        updated_price_krw: int | None = None,
        detail: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> MutationOutcome:
        """Construct a server-verified ``update_price`` or ``delist`` success outcome."""
        return cls(
            succeeded=True,
            verified=True,
            reconcile_required=False,
            remote_listing_id=remote_listing_id,
            updated_price_krw=updated_price_krw,
            detail=detail,
            metadata=dict(metadata) if metadata is not None else {},
        )

    @classmethod
    def quarantine_reconcile(
        cls,
        *,
        error_detail: str,
        remote_listing_id: str | None = None,
        forensic_bundle: ForensicBundle | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MutationOutcome:
        """Quarantine an unverified price update or delist into ``RECONCILE_REQUIRED``."""
        return cls(
            succeeded=False,
            verified=False,
            reconcile_required=True,
            remote_listing_id=remote_listing_id,
            error_detail=error_detail,
            forensic_bundle=forensic_bundle,
            metadata=dict(metadata) if metadata is not None else {},
        )


class ChannelAdapter[T_Transport: Transport](ABC):
    """Generic base contract for all Tier-1 (WebCDP) and Tier-2 (MobileADB) channel plugins."""

    def __init__(
        self,
        *,
        channel_code: ChannelCode,
        account_id: str,
        transport: T_Transport,
    ) -> None:
        cleaned_account = account_id.strip()
        if not cleaned_account:
            raise ValueError("ChannelAdapter account_id must be non-empty")
        self._channel_code = channel_code
        self._account_id = cleaned_account
        self._transport: T_Transport = transport

    @property
    def channel_code(self) -> ChannelCode:
        """Marketplace identifier (``bunjang``, ``fruits``, ``band``, ``karrot``, etc.)."""
        return self._channel_code

    @property
    def account_id(self) -> str:
        """Isolated seller account slot (e.g. ``'default'``, ``'secondary'``)."""
        return self._account_id

    @property
    def transport(self) -> T_Transport:
        """Underlying ``WebCDPTransport`` or ``MobileADBTransport`` instance."""
        return self._transport

    @property
    def transport_kind(self) -> TransportKind:
        """Return ``WEB_CDP`` or ``MOBILE_ADB`` from the bound transport."""
        return self._transport.kind

    @property
    def adapter_key(self) -> tuple[ChannelCode, str]:
        """Composite registry key ``(channel_code, account_id)``."""
        return (self._channel_code, self._account_id)

    @abstractmethod
    def publish(self, request: PublishRequest) -> PublishOutcome:
        """Publish or schedule a listing and verify server-side reflection."""

    @abstractmethod
    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        """Mutate listing price to ``new_price_krw`` (KRW int) and verify reflection."""

    @abstractmethod
    def sync_sold(
        self,
        active_listings: Sequence[ChannelListing] = (),
    ) -> tuple[SoldSignal, ...]:
        """Scan remote marketplace state and emit verified ``SoldSignal`` items."""

    @abstractmethod
    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        """Remove or mark sold-out on the remote marketplace and verify removal."""

    @abstractmethod
    def health_check(self) -> TransportHealth:
        """Verify transport reachability and seller workspace readiness."""
