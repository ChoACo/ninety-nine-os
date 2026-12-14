"""Tier-0 Storefront REST ChannelAdapter implementation (v2.0.5)."""

from __future__ import annotations

from collections.abc import Sequence

from nnos.channels.base import (
    ChannelAdapter,
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.channels.storefront.config import StorefrontConfig
from nnos.channels.storefront.mapper import (
    build_storefront_publish_payload,
    parse_storefront_sold_signal,
)
from nnos.domain.entities import ChannelListing
from nnos.domain.enums import ChannelCode
from nnos.transports.base import TransportHealth
from nnos.transports.rest_api import RestApiTransport


class StorefrontRestAdapter(ChannelAdapter[RestApiTransport]):
    """Loosely coupled official REST adapter for ninety-nine-vintage.store.

    Contract endpoints (rebuild-proof):
    - ``POST  /api/os/products``                  (idempotent upsert/publish)
    - ``PATCH /api/os/products/{remote_id}/price`` (price update)
    - ``POST  /api/os/products/{remote_id}/hide``  (hide/sold-out; never hard-deletes)
    - ``GET   /api/os/orders/sold``                (verified sold orders feed)
    - ``GET   /api/os/health``                     (liveness & auth probe)
    """

    def __init__(
        self,
        *,
        transport: RestApiTransport,
        config: StorefrontConfig | None = None,
        account_id: str | None = None,
    ) -> None:
        self._config = config or StorefrontConfig(base_url=transport.base_url)
        resolved_account = (account_id or self._config.account_id).strip() or "default"
        super().__init__(
            channel_code=ChannelCode.STOREFRONT,
            account_id=resolved_account,
            transport=transport,
        )

    def publish(self, request: PublishRequest) -> PublishOutcome:
        payload = build_storefront_publish_payload(
            request,
            store_slug=self._config.store_slug,
        )
        with self._transport.acquire_session(purpose="storefront_publish"):
            try:
                status_code, body = self._transport.request_json(
                    "POST",
                    "/api/os/products",
                    json_body=payload,
                    headers={"X-Idempotency-Key": request.idempotency_key},
                )
            except Exception as exc:
                return PublishOutcome.quarantine_reconcile(
                    error_detail=f"Storefront publish request error: {exc}",
                    forensic_bundle=self._transport.capture_forensics("publish_error"),
                )

        remote_id = str(body.get("remote_listing_id") or body.get("product_id") or "").strip()
        verified = (
            bool(body.get("verified", False))
            or str(body.get("status", "")).upper() == "ACTIVE"
        )
        if 200 <= status_code < 300 and remote_id and verified:
            remote_url = str(body.get("remote_url") or body.get("url") or "").strip() or None
            return PublishOutcome.verified_active(
                remote_listing_id=remote_id,
                remote_url=remote_url,
                channel_payload=body,
            )

        return PublishOutcome.quarantine_reconcile(
            error_detail=(
                f"Storefront publish unverified (HTTP {status_code}, "
                f"remote_id={remote_id!r}, verified={verified})"
            ),
            forensic_bundle=self._transport.capture_forensics("publish_unverified"),
            channel_payload=body,
        )

    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        if isinstance(new_price_krw, bool) or not isinstance(new_price_krw, int):
            raise TypeError("new_price_krw must be an integer KRW amount")
        if new_price_krw < 0:
            raise ValueError("new_price_krw must be >= 0")

        remote_id = str(listing.remote_listing_id or "").strip()
        if not remote_id:
            return MutationOutcome.quarantine_reconcile(
                error_detail="Storefront update_price requires remote_listing_id",
            )

        with self._transport.acquire_session(purpose="storefront_update_price"):
            try:
                status_code, body = self._transport.request_json(
                    "PATCH",
                    f"/api/os/products/{remote_id}/price",
                    json_body={"price_krw": new_price_krw, "sku_id": listing.sku_id},
                )
            except Exception as exc:
                return MutationOutcome.quarantine_reconcile(
                    error_detail=f"Storefront update_price error: {exc}",
                    remote_listing_id=remote_id,
                    forensic_bundle=self._transport.capture_forensics("update_price_error"),
                )

        echoed = body.get("price_krw")
        if 200 <= status_code < 300 and echoed == new_price_krw:
            return MutationOutcome.verified_ok(
                remote_listing_id=remote_id,
                updated_price_krw=new_price_krw,
                detail="Storefront price updated and verified",
                metadata=body,
            )

        return MutationOutcome.quarantine_reconcile(
            error_detail=(
                f"Storefront price update unverified (HTTP {status_code}, echoed={echoed!r})"
            ),
            remote_listing_id=remote_id,
            forensic_bundle=self._transport.capture_forensics("update_price_unverified"),
            metadata=body,
        )

    def sync_sold(
        self,
        active_listings: Sequence[ChannelListing] = (),
    ) -> tuple[SoldSignal, ...]:
        remote_ids = [
            str(item.remote_listing_id).strip()
            for item in active_listings
            if str(item.remote_listing_id or "").strip()
        ]
        params = {"remote_ids": ",".join(remote_ids)} if remote_ids else None
        with self._transport.acquire_session(purpose="storefront_sync_sold"):
            status_code, body = self._transport.request_json(
                "GET",
                "/api/os/orders/sold",
                params=params,
            )
        if not (200 <= status_code < 300):
            return ()

        raw_items = body.get("orders") or body.get("items") or body.get("data") or []
        if not isinstance(raw_items, list):
            return ()

        signals: list[SoldSignal] = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            parsed = parse_storefront_sold_signal(entry, account_id=self._account_id)
            if parsed is not None:
                signals.append(parsed)
        return tuple(signals)

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        """Hide/mark sold-out on the storefront (never hard-deletes remote products)."""
        remote_id = str(listing.remote_listing_id or "").strip()
        if not remote_id:
            return MutationOutcome.quarantine_reconcile(
                error_detail="Storefront delist requires remote_listing_id",
            )

        with self._transport.acquire_session(purpose="storefront_hide"):
            try:
                status_code, body = self._transport.request_json(
                    "POST",
                    f"/api/os/products/{remote_id}/hide",
                    json_body={"reason": reason or "cross_channel_sold", "sku_id": listing.sku_id},
                )
            except Exception as exc:
                return MutationOutcome.quarantine_reconcile(
                    error_detail=f"Storefront hide error: {exc}",
                    remote_listing_id=remote_id,
                    forensic_bundle=self._transport.capture_forensics("hide_error"),
                )

        hidden = bool(body.get("hidden", False)) or str(body.get("status", "")).upper() in {
            "HIDDEN",
            "SOLD_OUT",
            "DELISTED",
        }
        if 200 <= status_code < 300 and hidden:
            return MutationOutcome.verified_ok(
                remote_listing_id=remote_id,
                detail="Storefront product hidden and verified",
                metadata=body,
            )

        return MutationOutcome.quarantine_reconcile(
            error_detail=f"Storefront hide unverified (HTTP {status_code})",
            remote_listing_id=remote_id,
            forensic_bundle=self._transport.capture_forensics("hide_unverified"),
            metadata=body,
        )

    def health_check(self) -> TransportHealth:
        return self._transport.check_transport()


__all__ = ["StorefrontRestAdapter"]
