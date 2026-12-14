"""PR-80 (v2.0.5): Tier-0 Storefront REST ChannelAdapter & RestApiTransport tests."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from nnos.channels.base import PublishRequest
from nnos.channels.registry import ChannelRegistry
from nnos.channels.storefront import (
    DEFAULT_STOREFRONT_BASE_URL,
    StorefrontConfig,
    StorefrontRestAdapter,
)
from nnos.domain.entities import ChannelListing, Sku
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.transports.base import Transport, TransportKind
from nnos.transports.rest_api import RestApiTransport


def _sample_sku() -> Sku:
    return Sku(
        sku_id="sku-sf-1",
        sku_code="NN-SF-001",
        content_uid="uid-sf-001",
        title="[L] Ralph Lauren Polo Knit",
        brand="Polo Ralph Lauren",
        category="상의 > 니트",
        size="L",
        condition_grade="A+",
        color="네이비",
        material="면 100%",
        base_list_price_krw=49_000,
        description="깔끔한 상태의 폴로 니트입니다.",
        attributes={"tags": ["폴로", "니트", "빈티지"]},
        state=SkuState.READY,
    )


def _sample_listing() -> ChannelListing:
    return ChannelListing(
        listing_id="lst-sf-1",
        sku_id="sku-sf-1",
        channel_code=ChannelCode.STOREFRONT,
        account_id="default",
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="sf-prod-99",
        remote_url=f"{DEFAULT_STOREFRONT_BASE_URL}/products/sf-prod-99",
        listed_price_krw=49_000,
    )


def test_storefront_adapter_full_lifecycle_and_registry(tmp_path: Path) -> None:
    seen_requests: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            (request.method, request.url.path, request.headers.get("Authorization", ""))
        )
        if request.method == "GET" and request.url.path == "/api/os/health":
            return httpx.Response(200, json={"ok": True, "status": "healthy"})
        if request.method == "POST" and request.url.path == "/api/os/products":
            body = json.loads(request.content.decode("utf-8"))
            assert request.headers.get("X-Idempotency-Key") == "idem-sf-1"
            assert body["sku_code"] == "NN-SF-001"
            assert body["price_krw"] == 49_000
            return httpx.Response(
                201,
                json={
                    "remote_listing_id": "sf-prod-99",
                    "remote_url": f"{DEFAULT_STOREFRONT_BASE_URL}/products/sf-prod-99",
                    "verified": True,
                    "status": "ACTIVE",
                },
            )
        if request.method == "PATCH" and request.url.path == "/api/os/products/sf-prod-99/price":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, json={"price_krw": body["price_krw"]})
        if request.method == "GET" and request.url.path == "/api/os/orders/sold":
            return httpx.Response(
                200,
                json={
                    "orders": [
                        {
                            "remote_listing_id": "sf-prod-99",
                            "sku_id": "sku-sf-1",
                            "sku_code": "NN-SF-001",
                            "final_sold_price_krw": 45_000,
                            "buyer_name": "김민수",
                        }
                    ]
                },
            )
        if request.method == "POST" and request.url.path == "/api/os/products/sf-prod-99/hide":
            return httpx.Response(200, json={"hidden": True, "status": "HIDDEN"})
        return httpx.Response(404, json={"detail": "not found"})

    transport = RestApiTransport(
        base_url=DEFAULT_STOREFRONT_BASE_URL,
        api_token="secret-token-123",
        forensic_root=tmp_path,
        http_transport=httpx.MockTransport(handler),
    )
    assert isinstance(transport, Transport)
    assert transport.kind == TransportKind.REST_API

    adapter = StorefrontRestAdapter(
        transport=transport,
        config=StorefrontConfig(base_url=DEFAULT_STOREFRONT_BASE_URL, api_token="secret-token-123"),
    )
    registry = ChannelRegistry()
    registry.register(adapter)
    assert registry.get(ChannelCode.STOREFRONT, "default") is adapter
    assert registry.list_by_transport_kind(TransportKind.REST_API) == (adapter,)

    health = adapter.health_check()
    assert health.connected and health.target_ready

    pub = adapter.publish(
        PublishRequest(
            sku=_sample_sku(),
            channel_code=ChannelCode.STOREFRONT,
            account_id="default",
            price_krw=49_000,
            media_paths=(tmp_path / "front.jpg",),
            idempotency_key="idem-sf-1",
        )
    )
    assert pub.succeeded and pub.verified
    assert pub.listing_status == ListingStatus.ACTIVE
    assert pub.remote_listing_id == "sf-prod-99"

    upd = adapter.update_price(_sample_listing(), 45_000)
    assert upd.succeeded and upd.verified and upd.updated_price_krw == 45_000

    sold = adapter.sync_sold([_sample_listing()])
    assert len(sold) == 1
    assert sold[0].channel_code == ChannelCode.STOREFRONT
    assert sold[0].final_sold_price_krw == 45_000
    assert sold[0].winning_bidder_name == "김민수"

    hide = adapter.delist(_sample_listing(), reason="band_sold")
    assert hide.succeeded and hide.verified

    assert all(auth == "Bearer secret-token-123" for _m, _p, auth in seen_requests)
    transport.close()


def test_storefront_adapter_fail_closed_quarantine_and_krw_guard(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/os/products":
            return httpx.Response(200, json={"remote_listing_id": "sf-1", "verified": False})
        if request.method == "PATCH":
            return httpx.Response(200, json={"price_krw": 99_999})
        return httpx.Response(500, json={"detail": "boom"})

    transport = RestApiTransport(
        base_url=DEFAULT_STOREFRONT_BASE_URL,
        forensic_root=tmp_path,
        http_transport=httpx.MockTransport(handler),
    )
    adapter = StorefrontRestAdapter(transport=transport)

    pub = adapter.publish(
        PublishRequest(
            sku=_sample_sku(),
            channel_code=ChannelCode.STOREFRONT,
            account_id="default",
            price_krw=49_000,
            media_paths=(),
            idempotency_key="idem-sf-2",
        )
    )
    assert not pub.succeeded and pub.reconcile_required
    assert pub.listing_status == ListingStatus.RECONCILE_REQUIRED
    assert pub.forensic_bundle is not None

    upd = adapter.update_price(_sample_listing(), 45_000)
    assert not upd.succeeded and upd.reconcile_required

    with pytest.raises(TypeError):
        adapter.update_price(_sample_listing(), 45000.5)  # type: ignore[arg-type]

    transport.close()
