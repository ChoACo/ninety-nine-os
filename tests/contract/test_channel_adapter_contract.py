"""Contract tests for PR-3.1 ``ChannelAdapter``, ``ChannelRegistry``, and ``MobileADBTransport``."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from nnos.channels import (
    ChannelAdapter,
    ChannelAlreadyRegisteredError,
    ChannelNotRegisteredError,
    ChannelRegistry,
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.domain.entities import ChannelListing, Sku
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.transports import (
    CHARAN_PACKAGE,
    DEFAULT_BAND_URL,
    KARROT_PACKAGE,
    AdbCommandResult,
    AdbRunner,
    MobileADBTransport,
    Transport,
    TransportBusyError,
    TransportHealth,
    TransportKind,
    WebCDPTransport,
)


def _sample_sku() -> Sku:
    return Sku(
        sku_id="sku_001",
        sku_code="NN-261201-001",
        content_uid="c" * 64,
        state=SkuState.ANALYZED,
        title="Barbour Bedale Waxed Jacket",
        brand="Barbour",
        size="L",
        category="자켓",
        gender_target=GenderTarget.MEN,
        sourcing_cost_krw=45_000,
        base_list_price_krw=160_000,
        band_list_price_krw=135_000,
    )


@dataclass
class FakeAdbRunner:
    """Deterministic in-memory ``AdbRunner`` simulating an Android device without ``adb.exe``."""

    serial: str = "127.0.0.1:5555"
    online: bool = True
    installed_packages: set[str] = field(
        default_factory=lambda: {KARROT_PACKAGE, CHARAN_PACKAGE}
    )
    foreground_package: str = "com.android.launcher3"
    ui_xml: str = '<hierarchy rotation="0"><node text="당근 글쓰기" /></hierarchy>'
    commands: list[tuple[str, ...]] = field(default_factory=list)

    def run(self, args: Sequence[str], *, timeout_sec: float = 15.0) -> AdbCommandResult:
        _ = timeout_sec
        cmd = tuple(str(a) for a in args)
        self.commands.append(cmd)

        if cmd[:1] == ("connect",):
            self.online = True
            return AdbCommandResult(cmd, 0, f"connected to {cmd[1]}")
        if cmd[:1] == ("disconnect",):
            return AdbCommandResult(cmd, 0, f"disconnected {cmd[1]}")

        # Commands scoped via (-s, <serial>, ...)
        sub = cmd[2:] if len(cmd) >= 2 and cmd[0] == "-s" else cmd
        if not self.online:
            return AdbCommandResult(cmd, 1, "", "error: device offline")

        if sub == ("get-state",):
            return AdbCommandResult(cmd, 0, "device\n")
        if len(sub) == 4 and sub[:3] == ("shell", "pm", "path"):
            pkg = sub[3]
            if pkg in self.installed_packages:
                return AdbCommandResult(cmd, 0, f"package:/data/app/{pkg}/base.apk\n")
            return AdbCommandResult(cmd, 1, "", "")
        if sub[:3] == ("shell", "mkdir", "-p"):
            return AdbCommandResult(cmd, 0, "")
        if sub[:1] == ("push",):
            return AdbCommandResult(cmd, 0, "1 file pushed.")
        if sub[:4] == ("shell", "am", "broadcast", "-a"):
            return AdbCommandResult(cmd, 0, "Broadcast completed: result=0")
        if sub[:3] == ("shell", "uiautomator", "dump"):
            return AdbCommandResult(cmd, 0, f"UI hierchary dumped to: {sub[3]}")
        if sub[:2] == ("exec-out", "cat"):
            return AdbCommandResult(cmd, 0, self.ui_xml)
        if sub == ("shell", "dumpsys", "window", "displays"):
            return AdbCommandResult(cmd, 0, f"mCurrentFocus=Window{{u0 {self.foreground_package}}}")
        if sub[:3] == ("shell", "monkey", "-p"):
            self.foreground_package = sub[3]
            return AdbCommandResult(cmd, 0, "Events injected: 1")
        if sub[:4] == ("shell", "am", "start", "-n"):
            self.foreground_package = sub[4].split("/", 1)[0]
            return AdbCommandResult(cmd, 0, "Starting: Intent")
        return AdbCommandResult(cmd, 0, "")


class MockWebCdpAdapter(ChannelAdapter[WebCDPTransport]):
    """Mock WebCDP ``ChannelAdapter`` exercising common publish/price/sold/delist contracts."""

    def __init__(
        self,
        *,
        channel_code: ChannelCode,
        account_id: str,
        transport: WebCDPTransport,
    ) -> None:
        super().__init__(channel_code=channel_code, account_id=account_id, transport=transport)
        self.remote_store: dict[str, int] = {}
        self.simulate_ambiguous_submit = False

    def publish(self, request: PublishRequest) -> PublishOutcome:
        with self.transport.acquire_session("publish", blocking=False):
            if self.simulate_ambiguous_submit:
                bundle = self.transport.capture_forensics("ambiguous_submit")
                return PublishOutcome.quarantine_reconcile(
                    error_detail="Post-click verification timed out before sleep",
                    forensic_bundle=bundle,
                )
            remote_id = f"{self.channel_code.value}_{self.account_id}_{request.sku.sku_id}"
            self.remote_store[remote_id] = request.price_krw
            if request.scheduled_for_kst is not None:
                return PublishOutcome.verified_reserved(
                    remote_listing_id=remote_id,
                    remote_url=f"{self.transport.target_url}/{remote_id}",
                    channel_payload={"scheduled_for_kst": request.scheduled_for_kst},
                )
            return PublishOutcome.verified_active(
                remote_listing_id=remote_id,
                remote_url=f"{self.transport.target_url}/{remote_id}",
            )

    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        with self.transport.acquire_session("update_price", blocking=False):
            assert listing.remote_listing_id is not None
            self.remote_store[listing.remote_listing_id] = new_price_krw
            return MutationOutcome.verified_ok(
                remote_listing_id=listing.remote_listing_id,
                updated_price_krw=new_price_krw,
            )

    def sync_sold(
        self,
        active_listings: Sequence[ChannelListing] = (),
    ) -> tuple[SoldSignal, ...]:
        with self.transport.acquire_session("sync_sold", blocking=False):
            signals: list[SoldSignal] = []
            for item in active_listings:
                if item.remote_listing_id and item.remote_listing_id in self.remote_store:
                    signals.append(
                        SoldSignal(
                            channel_code=self.channel_code,
                            account_id=self.account_id,
                            remote_listing_id=item.remote_listing_id,
                            final_sold_price_krw=142_000,
                            sku_id=item.sku_id,
                            price_source="HIGHEST_BID",
                            winning_bidder_name="김빈티지",
                            winning_comment_text="14.2 입찰합니다",
                        )
                    )
            return tuple(signals)

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        with self.transport.acquire_session("delist", blocking=False):
            if listing.remote_listing_id:
                self.remote_store.pop(listing.remote_listing_id, None)
            return MutationOutcome.verified_ok(
                remote_listing_id=listing.remote_listing_id,
                metadata={"reason": reason},
            )

    def health_check(self) -> TransportHealth:
        return self.transport.check_transport()


class MockMobileAdbAdapter(ChannelAdapter[MobileADBTransport]):
    """Mock MobileADB ``ChannelAdapter`` exercising gallery staging, UI dump, and contract DTOs."""

    def publish(self, request: PublishRequest) -> PublishOutcome:
        with self.transport.acquire_session("publish", blocking=False):
            self.transport.ensure_foreground_app()
            staged = self.transport.stage_media_to_gallery(
                request.media_paths,
                remote_subdir=request.sku.sku_id,
            )
            xml = self.transport.dump_ui_hierarchy()
            assert "<hierarchy" in xml
            remote_id = f"adb_{self.channel_code.value}_{request.sku.sku_id}"
            return PublishOutcome.verified_active(
                remote_listing_id=remote_id,
                channel_payload={"staged_media": list(staged)},
            )

    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        with self.transport.acquire_session("update_price", blocking=False):
            return MutationOutcome.verified_ok(
                remote_listing_id=listing.remote_listing_id,
                updated_price_krw=new_price_krw,
            )

    def sync_sold(
        self,
        active_listings: Sequence[ChannelListing] = (),
    ) -> tuple[SoldSignal, ...]:
        with self.transport.acquire_session("sync_sold", blocking=False):
            return tuple(
                SoldSignal(
                    channel_code=self.channel_code,
                    account_id=self.account_id,
                    remote_listing_id=item.remote_listing_id or item.listing_id,
                    final_sold_price_krw=item.listed_price_krw,
                    sku_id=item.sku_id,
                )
                for item in active_listings
            )

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        with self.transport.acquire_session("delist", blocking=False):
            return MutationOutcome.verified_ok(
                remote_listing_id=listing.remote_listing_id,
                metadata={"reason": reason},
            )

    def health_check(self) -> TransportHealth:
        return self.transport.check_transport()


def test_channel_registry_and_web_mobile_adapter_shared_contracts(tmp_path: Path) -> None:
    """Verify ChannelRegistry, WebCDP + MobileADB adapters, KRW int guards, and Fail-Closed DTOs."""
    photo_1 = tmp_path / "front.jpg"
    photo_2 = tmp_path / "tag.jpg"
    photo_1.write_bytes(b"jpeg-1")
    photo_2.write_bytes(b"jpeg-2")

    # 1. Build WebCDP (Band 2 accounts) and MobileADB (Karrot + Charan sharing 1 device)
    band_t1 = WebCDPTransport(
        channel_name="band",
        account_id="default",
        target_url=DEFAULT_BAND_URL,
        profile_root=tmp_path / "band_default",
        forensics_root=tmp_path / "forensics",
    )
    band_t2 = WebCDPTransport(
        channel_name="band",
        account_id="secondary",
        target_url=DEFAULT_BAND_URL,
        profile_root=tmp_path / "band_secondary",
        forensics_root=tmp_path / "forensics",
    )

    adb_runner = FakeAdbRunner(serial="127.0.0.1:5555")
    assert isinstance(adb_runner, AdbRunner)
    karrot_transport = MobileADBTransport(
        device_serial="127.0.0.1:5555",
        app_package=KARROT_PACKAGE,
        forensics_root=tmp_path / "forensics",
        adb_runner=adb_runner,
    )
    charan_transport = MobileADBTransport(
        device_serial="127.0.0.1:5555",
        app_package=CHARAN_PACKAGE,
        forensics_root=tmp_path / "forensics",
        adb_runner=adb_runner,
    )

    assert isinstance(band_t1, Transport)
    assert isinstance(karrot_transport, Transport)

    band_default = MockWebCdpAdapter(
        channel_code=ChannelCode.BAND,
        account_id="default",
        transport=band_t1,
    )
    band_secondary = MockWebCdpAdapter(
        channel_code=ChannelCode.BAND,
        account_id="secondary",
        transport=band_t2,
    )
    karrot_adapter = MockMobileAdbAdapter(
        channel_code=ChannelCode.KARROT,
        account_id="default",
        transport=karrot_transport,
    )
    charan_adapter = MockMobileAdbAdapter(
        channel_code=ChannelCode.CHARAN,
        account_id="default",
        transport=charan_transport,
    )

    # 2. Registry registration, duplicate guard, lookup, and transport-kind filtering
    registry = ChannelRegistry()
    registry.register(band_default)
    registry.register(band_secondary)
    registry.register(karrot_adapter)
    registry.register(charan_adapter)

    assert len(registry) == 4
    assert ChannelCode.BAND in registry
    assert (ChannelCode.KARROT, "default") in registry

    with pytest.raises(ChannelAlreadyRegisteredError):
        registry.register(band_default)
    registry.register(band_default, replace=True)

    with pytest.raises(ChannelNotRegisteredError):
        registry.get(ChannelCode.JOONGNA, "default")
    assert registry.find(ChannelCode.JOONGNA, "default") is None

    assert registry.list_by_channel(ChannelCode.BAND) == (band_default, band_secondary)
    assert registry.list_by_transport_kind(TransportKind.WEB_CDP) == (band_default, band_secondary)
    assert registry.list_by_transport_kind(TransportKind.MOBILE_ADB) == (
        karrot_adapter,
        charan_adapter,
    )
    assert len(registry.transports()) == 4

    health_map = registry.health_check_all()
    assert health_map[(ChannelCode.KARROT, "default")].connected is True
    assert health_map[(ChannelCode.KARROT, "default")].target_ready is True

    # 3. Verify WebCDP scheduled publish -> update_price -> sync_sold -> delist -> reconcile
    sku = _sample_sku()
    band_req = PublishRequest(
        sku=sku,
        channel_code=ChannelCode.BAND,
        account_id="default",
        price_krw=135_000,
        media_paths=(photo_1, photo_2),
        idempotency_key="pub:sku_001:band:default",
        scheduled_for_kst="2026-12-02T10:00:00+09:00",
    )
    band_pub = registry.get(ChannelCode.BAND, "default").publish(band_req)
    assert band_pub.succeeded is True
    assert band_pub.verified is True
    assert band_pub.listing_status == ListingStatus.RESERVED
    assert band_pub.remote_listing_id == "band_default_sku_001"

    band_listing = ChannelListing(
        listing_id="lst_band_1",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=135_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id=band_pub.remote_listing_id,
        remote_url=band_pub.remote_url,
    )
    price_mut = band_default.update_price(band_listing, 129_000)
    assert price_mut.succeeded is True
    assert price_mut.updated_price_krw == 129_000

    sold_signals = band_default.sync_sold((band_listing,))
    assert len(sold_signals) == 1
    assert sold_signals[0].final_sold_price_krw == 142_000
    assert sold_signals[0].price_source == "HIGHEST_BID"

    delist_mut = band_default.delist(band_listing, reason="SOLD_ELSEWHERE")
    assert delist_mut.succeeded is True
    assert delist_mut.metadata["reason"] == "SOLD_ELSEWHERE"

    # Fail-closed quarantine on ambiguous WebCDP submission
    band_default.simulate_ambiguous_submit = True
    quarantined = band_default.publish(band_req)
    assert quarantined.succeeded is False
    assert quarantined.verified is False
    assert quarantined.reconcile_required is True
    assert quarantined.listing_status == ListingStatus.RECONCILE_REQUIRED
    assert quarantined.forensic_bundle is not None
    assert quarantined.forensic_bundle.artifacts["metadata"].is_file()

    # 4. Verify MobileADB publish (foreground app + gallery push + MediaScanner + UI XML dump)
    karrot_req = PublishRequest(
        sku=sku,
        channel_code=ChannelCode.KARROT,
        account_id="default",
        price_krw=160_000,
        media_paths=(photo_1, photo_2),
        idempotency_key="pub:sku_001:karrot:default",
    )
    karrot_pub = karrot_adapter.publish(karrot_req)
    assert karrot_pub.succeeded is True
    assert karrot_pub.listing_status == ListingStatus.ACTIVE
    assert karrot_pub.channel_payload["staged_media"] == [
        "/sdcard/Pictures/NinetyNineOS/sku_001/00_front.jpg",
        "/sdcard/Pictures/NinetyNineOS/sku_001/01_tag.jpg",
    ]
    assert adb_runner.foreground_package == KARROT_PACKAGE

    # Two mobile apps sharing one Android device serial MUST share the device mutex!
    with karrot_transport.acquire_session("publish", blocking=False):
        with pytest.raises(TransportBusyError):
            with charan_transport.acquire_session("sync_sold", blocking=False):
                pass

    # Post-sleep ADB heal reconnects offline TCP emulator and restores health
    adb_runner.online = False
    assert karrot_transport.check_transport().connected is False
    healed_adb = karrot_transport.heal_after_sleep()
    assert healed_adb.connected is True
    assert healed_adb.target_ready is True

    adb_forensics = karrot_transport.capture_forensics("karrot_layout_drift")
    assert adb_forensics.artifacts["ui_hierarchy"].is_file()
    assert adb_forensics.artifacts["metadata"].is_file()


def test_fail_closed_and_integer_krw_contract_invariants() -> None:
    """Enforce integer-only KRW amounts and forbid succeeded=True when verified=False."""
    sku = _sample_sku()

    with pytest.raises(TypeError, match="integer KRW"):
        PublishRequest(
            sku=sku,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            price_krw=150_000.0,  # type: ignore[arg-type]
            media_paths=(),
            idempotency_key="bad_float",
        )

    with pytest.raises(TypeError, match="integer KRW"):
        SoldSignal(
            channel_code=ChannelCode.FRUITS,
            account_id="default",
            remote_listing_id="item_1",
            final_sold_price_krw=True,  # bool is a subclass of int in Python — must reject!
        )

    with pytest.raises(ValueError, match="Fail-closed violation"):
        PublishOutcome(
            succeeded=True,
            verified=False,
            listing_status=ListingStatus.ACTIVE,
        )

    with pytest.raises(ValueError, match="Fail-closed violation"):
        MutationOutcome(
            succeeded=True,
            verified=False,
        )
