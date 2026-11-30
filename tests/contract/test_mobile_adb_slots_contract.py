"""Contract coverage for the three Fail-Closed MobileADB extension slots."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from nnos.channels.base import PublishRequest
from nnos.channels.mobile_slots import CharanAdapter, JoongnaAdapter, KarrotAdapter
from nnos.channels.registry import ChannelAlreadyRegisteredError, ChannelRegistry
from nnos.domain.entities import Sku
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.transports.mobile_adb import (
    CHARAN_PACKAGE,
    JOONGNA_PACKAGE,
    KARROT_PACKAGE,
    AdbCommandResult,
    MobileADBTransport,
)


@dataclass
class MockAdbRunner:
    packages: set[str] = field(
        default_factory=lambda: {KARROT_PACKAGE, CHARAN_PACKAGE, JOONGNA_PACKAGE}
    )
    foreground: str = "com.android.launcher3"
    commands: list[tuple[str, ...]] = field(default_factory=list)

    def run(self, args: Sequence[str], *, timeout_sec: float = 15.0) -> AdbCommandResult:
        _ = timeout_sec
        command = tuple(args)
        self.commands.append(command)
        scoped = command[2:] if command[:1] == ("-s",) else command
        if scoped == ("get-state",):
            return AdbCommandResult(command, 0, "device")
        if scoped[:3] == ("shell", "pm", "path"):
            package = scoped[3]
            if package in self.packages:
                return AdbCommandResult(command, 0, f"package:/data/app/{package}/base.apk")
            return AdbCommandResult(command, 1, "")
        if scoped == ("shell", "dumpsys", "window", "displays"):
            return AdbCommandResult(command, 0, self.foreground)
        if scoped[:3] == ("shell", "monkey", "-p"):
            self.foreground = scoped[3]
            return AdbCommandResult(command, 0, "Events injected: 1")
        if scoped[:3] == ("shell", "mkdir", "-p"):
            return AdbCommandResult(command, 0, "")
        if scoped[:1] == ("push",):
            return AdbCommandResult(command, 0, "1 file pushed")
        if scoped[:4] == ("shell", "am", "broadcast", "-a"):
            return AdbCommandResult(command, 0, "Broadcast completed")
        if scoped[:3] == ("shell", "uiautomator", "dump"):
            return AdbCommandResult(command, 0, "UI hierarchy dumped")
        if scoped[:2] == ("exec-out", "cat"):
            return AdbCommandResult(command, 0, '<hierarchy><node text="상품 등록"/></hierarchy>')
        return AdbCommandResult(command, 0, "")


def _adapter(
    code: ChannelCode,
    package: str,
    runner: MockAdbRunner,
    tmp_path: Path,
    account: str = "default",
) -> KarrotAdapter | CharanAdapter | JoongnaAdapter:
    transport = MobileADBTransport(
        device_serial="emulator-5554",
        app_package=package,
        forensics_root=tmp_path / "forensics",
        adb_runner=runner,
    )
    if code == ChannelCode.KARROT:
        return KarrotAdapter(transport=transport, account_id=account)
    if code == ChannelCode.CHARAN:
        return CharanAdapter(transport=transport, account_id=account)
    return JoongnaAdapter(transport=transport, account_id=account)


@pytest.mark.parametrize(
    ("code", "package", "adapter_type"),
    [
        (ChannelCode.KARROT, KARROT_PACKAGE, KarrotAdapter),
        (ChannelCode.CHARAN, CHARAN_PACKAGE, CharanAdapter),
        (ChannelCode.JOONGNA, JOONGNA_PACKAGE, JoongnaAdapter),
    ],
)
def test_mobile_slot_registry_health_and_fail_closed_publish(
    code: ChannelCode,
    package: str,
    adapter_type: type[KarrotAdapter] | type[CharanAdapter] | type[JoongnaAdapter],
    tmp_path: Path,
) -> None:
    runner = MockAdbRunner()
    adapter = _adapter(code, package, runner, tmp_path)
    registry = ChannelRegistry()
    registry.register(adapter)
    assert registry.get(code) is adapter
    assert isinstance(adapter, adapter_type)
    assert adapter.health_check().connected is True
    assert adapter.health_check().target_ready is True

    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"fake-image")
    request = PublishRequest(
        sku=Sku(
            sku_id="sku-mobile",
            sku_code="NN-MOBILE-1",
            content_uid="c" * 64,
            state=SkuState.ANALYZED,
            title="테스트 상품",
            gender_target=GenderTarget.MEN,
        ),
        channel_code=code,
        account_id="default",
        price_krw=10_000,
        media_paths=(photo,),
        idempotency_key=f"{code}:sku-mobile",
    )
    outcome = adapter.publish(request)
    assert outcome.reconcile_required is True
    assert outcome.listing_status == ListingStatus.RECONCILE_REQUIRED
    assert outcome.channel_payload["submission_attempted"] is False
    commands_text = " ".join(" ".join(command) for command in runner.commands)
    assert "uiautomator dump" in commands_text
    assert "push" in commands_text
    assert "dumpsys window displays" in commands_text

    replacement = _adapter(code, package, runner, tmp_path, account="default")
    with pytest.raises(ChannelAlreadyRegisteredError):
        registry.register(replacement)
    registry.register(replacement, replace=True)
    assert registry.get(code) is replacement
