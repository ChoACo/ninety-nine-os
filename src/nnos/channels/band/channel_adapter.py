"""Lightweight BAND ``ChannelAdapter`` delegating all remote work to ``ShellBandBridge`` (PR-30.0A).

This module intentionally contains no BAND DOM selectors, crawling, or posting code.
The verified shell BAND engine (``shell_band/*`` + :class:`ShellBandBridge`) is the single
source of truth for reservations, own-post scans, and account sessions.
"""

from __future__ import annotations

from collections.abc import Sequence

from nnos.channels.band.shell_bridge import ShellBandBridge
from nnos.channels.base import (
    ChannelAdapter,
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.domain.entities import ChannelListing
from nnos.domain.enums import ChannelCode
from nnos.transports.base import TransportHealth
from nnos.transports.web_cdp import WebCDPTransport

_UNSUPPORTED_DETAIL = (
    "BAND 원격 조작은 ShellBandBridge가 전담합니다. "
    "이 어댑터는 DOM 셀렉터/크롤링을 직접 수행하지 않습니다."
)


class BandAdapter(ChannelAdapter[WebCDPTransport]):
    """Register BAND in the channel registry while delegating real work to ``ShellBandBridge``."""

    def __init__(
        self,
        *,
        transport: WebCDPTransport,
        account_id: str = "default",
        bridge: ShellBandBridge | None = None,
    ) -> None:
        super().__init__(
            channel_code=ChannelCode.BAND,
            account_id=account_id,
            transport=transport,
        )
        self._bridge = bridge

    @property
    def bridge(self) -> ShellBandBridge:
        """Return the injected bridge, or fail closed with an actionable error."""
        if self._bridge is None:
            raise NotImplementedError(
                "BandAdapter에 ShellBandBridge가 주입되지 않았습니다. "
                "ShellBandBridge를 직접 사용하거나 bridge=...로 전달하세요."
            )
        return self._bridge

    def publish(self, request: PublishRequest) -> PublishOutcome:
        """Reject generic outbox publishing; the shell bridge owns BAND reservations."""
        del request
        raise NotImplementedError(
            f"{_UNSUPPORTED_DETAIL} 예약 발행은 ShellBandBridge.publish_cashflow_reservations() "
            "또는 publish_disposal_batch()를 사용하세요."
        )

    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        """Fail closed: price mutations are not exposed by the shell bridge."""
        return MutationOutcome.quarantine_reconcile(
            remote_listing_id=listing.remote_listing_id,
            error_detail=f"{_UNSUPPORTED_DETAIL} 가격 수정은 지원하지 않습니다.",
            metadata={"requested_price_krw": new_price_krw},
        )

    def sync_sold(
        self,
        active_listings: Sequence[ChannelListing] = (),
    ) -> tuple[SoldSignal, ...]:
        """Safe no-op: sale detection runs through ``ShellBandBridge.scan_and_mark_sold``."""
        del active_listings
        return ()

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        """Fail closed: remote deletion is not exposed by the shell bridge."""
        detail = reason or "delist"
        return MutationOutcome.quarantine_reconcile(
            remote_listing_id=listing.remote_listing_id,
            error_detail=f"{_UNSUPPORTED_DETAIL} 원격 삭제는 지원하지 않습니다 ({detail}).",
        )

    def health_check(self) -> TransportHealth:
        """Report dedicated Chrome CDP health without touching BAND DOM."""
        return self.transport.check_transport()


__all__ = ["BandAdapter"]
