"""Shared Fail-Closed behavior for unverified native-app marketplace slots."""

from __future__ import annotations

from collections.abc import Sequence

from nnos.channels.base import MutationOutcome, PublishOutcome, PublishRequest, SoldSignal
from nnos.domain.enums import ChannelCode
from nnos.transports.base import TransportHealth, TransportKind
from nnos.transports.mobile_adb import MobileADBTransport


def mobile_health_check(
    transport: MobileADBTransport,
    *,
    account_id: str,
) -> TransportHealth:
    base = transport.check_transport()
    if not base.connected or not base.target_ready:
        return base
    try:
        foreground = transport.ensure_foreground_app()
        hierarchy = transport.dump_ui_hierarchy()
        ready = foreground and "<hierarchy" in hierarchy
        return TransportHealth(
            kind=TransportKind.MOBILE_ADB,
            transport_id=transport.transport_id,
            connected=True,
            target_ready=ready,
            endpoint=base.endpoint,
            detail=(
                "앱 전경 상태와 UIAutomator 계층을 확인했습니다."
                if ready
                else "앱 전경 또는 UIAutomator 계층을 확인하지 못했습니다."
            ),
            metadata={
                **base.metadata,
                "account_id": account_id,
                "foreground": foreground,
                "ui_hierarchy_valid": "<hierarchy" in hierarchy,
            },
        )
    except Exception as exc:
        return TransportHealth(
            kind=TransportKind.MOBILE_ADB,
            transport_id=transport.transport_id,
            connected=True,
            target_ready=False,
            endpoint=base.endpoint,
            detail=f"모바일 앱 상태 확인 실패: {exc}",
            metadata={**base.metadata, "account_id": account_id},
        )


def mobile_publish(
    transport: MobileADBTransport,
    *,
    channel_code: ChannelCode,
    account_id: str,
    request: PublishRequest,
) -> PublishOutcome:
    if request.channel_code != channel_code or request.account_id != account_id:
        raise ValueError("PublishRequest 채널/계정이 모바일 슬롯과 일치하지 않습니다.")
    staged: tuple[str, ...] = ()
    try:
        with transport.acquire_session(f"{channel_code.value}_publish"):
            health = transport.check_transport()
            if not health.connected or not health.target_ready:
                raise RuntimeError(health.detail or "ADB 앱 설치/연결을 검증하지 못했습니다.")
            if not transport.ensure_foreground_app():
                raise RuntimeError("대상 앱 전경 상태를 확인하지 못했습니다.")
            staged = transport.stage_media_to_gallery(
                request.media_paths,
                remote_subdir=request.sku.sku_id,
            )
            hierarchy = transport.dump_ui_hierarchy()
            if "<hierarchy" not in hierarchy:
                raise RuntimeError("유효한 UIAutomator 계층을 확인하지 못했습니다.")
            raise RuntimeError("네이티브 등록 흐름/서버 반영이 미검증되어 제출을 차단했습니다.")
    except Exception as exc:
        forensic = None
        try:
            forensic = transport.capture_forensics(f"{channel_code.value}_unverified_slot")
        except Exception:
            pass
        return PublishOutcome.quarantine_reconcile(
            error_detail=f"모바일 슬롯 Fail-Closed 격리: {exc}",
            forensic_bundle=forensic,
            channel_payload={
                "slot_verified": False,
                "submission_attempted": False,
                "staged_media": list(staged),
            },
        )


def mobile_update_price(
    *,
    remote_listing_id: str | None,
    new_price_krw: int,
) -> MutationOutcome:
    if isinstance(new_price_krw, bool) or not isinstance(new_price_krw, int) or new_price_krw < 0:
        raise ValueError("new_price_krw must be a non-negative integer KRW amount")
    return MutationOutcome.quarantine_reconcile(
        remote_listing_id=remote_listing_id,
        error_detail="모바일 앱의 가격 변경/서버 반영 흐름이 미검증되어 자동 변경하지 않았습니다.",
        metadata={"requested_price_krw": new_price_krw},
    )


def mobile_delist(remote_listing_id: str | None, reason: str) -> MutationOutcome:
    return MutationOutcome.quarantine_reconcile(
        remote_listing_id=remote_listing_id,
        error_detail="모바일 앱의 판매중지/서버 반영 흐름이 미검증되어 자동 변경하지 않았습니다.",
        metadata={"reason": reason},
    )


def no_sold_signals(
    active_listings: Sequence[object],
) -> tuple[SoldSignal, ...]:
    """Return no sale signals until a marketplace-specific server state is verified."""
    _ = active_listings
    return ()


__all__ = [
    "mobile_delist",
    "mobile_health_check",
    "mobile_publish",
    "mobile_update_price",
    "no_sold_signals",
]
