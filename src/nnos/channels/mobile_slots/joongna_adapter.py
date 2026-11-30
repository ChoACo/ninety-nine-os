"""Fail-Closed Joongna mobile extension slot."""

from __future__ import annotations

from collections.abc import Sequence

from nnos.channels.base import (
    ChannelAdapter,
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.channels.mobile_slots._contract import (
    mobile_delist,
    mobile_health_check,
    mobile_publish,
    mobile_update_price,
    no_sold_signals,
)
from nnos.domain.entities import ChannelListing
from nnos.domain.enums import ChannelCode
from nnos.transports.base import TransportHealth
from nnos.transports.mobile_adb import JOONGNA_PACKAGE, MobileADBTransport


class JoongnaAdapter(ChannelAdapter[MobileADBTransport]):
    """Joongna slot; native UI publishing remains quarantined until verified."""

    app_package = "com.quisquic.joongna"

    def __init__(self, *, transport: MobileADBTransport, account_id: str = "default") -> None:
        if transport.app_package != JOONGNA_PACKAGE:
            raise ValueError(f"JoongnaAdapter requires package {JOONGNA_PACKAGE!r}")
        super().__init__(
            channel_code=ChannelCode.JOONGNA,
            account_id=account_id,
            transport=transport,
        )

    def publish(self, request: PublishRequest) -> PublishOutcome:
        return mobile_publish(
            self.transport,
            channel_code=self.channel_code,
            account_id=self.account_id,
            request=request,
        )

    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        return mobile_update_price(
            remote_listing_id=listing.remote_listing_id,
            new_price_krw=new_price_krw,
        )

    def sync_sold(
        self,
        active_listings: Sequence[ChannelListing] = (),
    ) -> tuple[SoldSignal, ...]:
        return no_sold_signals(active_listings)

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        return mobile_delist(listing.remote_listing_id, reason)

    def health_check(self) -> TransportHealth:
        return mobile_health_check(self.transport, account_id=self.account_id)


__all__ = ["JoongnaAdapter"]
