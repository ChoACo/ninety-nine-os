"""Unit tests for the lightweight ``ShellBandBridge``-backed BAND adapter (PR-30.0A)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from nnos.channels.band.channel_adapter import BandAdapter
from nnos.channels.base import ChannelAdapter, PublishRequest
from nnos.domain.entities import ChannelListing
from nnos.domain.enums import ChannelCode
from nnos.transports.base import TransportHealth, TransportKind


class _FakeTransport:
    """Minimal WebCDPTransport double exposing only the health contract."""

    kind = TransportKind.WEB_CDP
    transport_id = "band-test"

    def __init__(self) -> None:
        self.health_checks = 0

    def check_transport(self) -> TransportHealth:
        self.health_checks += 1
        return TransportHealth(
            kind=TransportKind.WEB_CDP,
            transport_id=self.transport_id,
            connected=True,
            target_ready=True,
            endpoint="ws://127.0.0.1:1/devtools/browser/test",
        )


def _adapter(
    *,
    account_id: str = "default",
    bridge: object | None = None,
    transport: _FakeTransport | None = None,
) -> BandAdapter:
    return BandAdapter(
        transport=cast(Any, transport or _FakeTransport()),
        account_id=account_id,
        bridge=cast(Any, bridge),
    )


def test_adapter_binds_band_channel_without_own_dom_workflows() -> None:
    adapter = _adapter(account_id="slot2")

    assert isinstance(adapter, ChannelAdapter)
    assert adapter.channel_code is ChannelCode.BAND
    assert adapter.account_id == "slot2"
    assert adapter.adapter_key == (ChannelCode.BAND, "slot2")


def test_publish_is_rejected_with_a_clear_shell_bridge_pointer() -> None:
    adapter = _adapter()

    with pytest.raises(NotImplementedError, match="ShellBandBridge"):
        adapter.publish(cast(PublishRequest, SimpleNamespace()))


def test_update_price_and_delist_fail_closed_without_remote_mutation() -> None:
    adapter = _adapter()
    listing = cast(ChannelListing, SimpleNamespace(remote_listing_id="band-post-1"))

    update = adapter.update_price(listing, 9_000)
    delist = adapter.delist(listing, reason="sold elsewhere")

    assert update.succeeded is False
    assert update.reconcile_required is True
    assert update.remote_listing_id == "band-post-1"
    assert "가격 수정" in update.error_detail
    assert update.metadata == {"requested_price_krw": 9_000}
    assert delist.succeeded is False
    assert delist.reconcile_required is True
    assert delist.remote_listing_id == "band-post-1"
    assert "원격 삭제" in delist.error_detail


def test_sync_sold_is_a_safe_noop_for_the_shell_owned_scanner() -> None:
    adapter = _adapter()

    assert adapter.sync_sold() == ()
    assert adapter.sync_sold((cast(ChannelListing, SimpleNamespace()),)) == ()


def test_health_check_delegates_to_the_transport_only() -> None:
    transport = _FakeTransport()
    adapter = _adapter(transport=transport)

    health = adapter.health_check()

    assert health.connected is True
    assert health.target_ready is True
    assert transport.health_checks == 1


def test_bridge_property_returns_the_injected_bridge_or_fails_closed() -> None:
    bridge = object()
    adapter = _adapter(bridge=bridge)

    assert adapter.bridge is bridge
    with pytest.raises(NotImplementedError, match="ShellBandBridge"):
        _adapter().bridge  # noqa: B018 - property access must raise
