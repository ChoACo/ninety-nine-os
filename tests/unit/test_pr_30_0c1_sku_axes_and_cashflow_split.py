"""PR-30.0C1 four-axis SKU model and cashflow module split regression tests."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

import nnos.services.cashflow_models as cashflow_models
import nnos.services.cashflow_reconcile as cashflow_reconcile
import nnos.services.cashflow_service as cashflow_service
from nnos.domain.entities import ChannelListing, Sku
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.domain.sku_axes import (
    ChannelExposureState,
    ExceptionAlertFlag,
    PreparationAxis,
    SaleSettlementAxis,
    SkuFourAxisStatus,
    compute_sku_four_axis_status,
)


def _sku(
    *,
    state: SkuState = SkuState.LISTED,
    attributes: dict[str, object] | None = None,
    sold_channel: ChannelCode | None = None,
    final_sold_price: int | None = None,
) -> Sku:
    return Sku(
        sku_id="sku-1",
        sku_code="NN-TEST-1",
        content_uid="content-1",
        state=state,
        title="테스트 자켓",
        brand="테스트",
        size="M",
        category="아우터",
        attributes=dict(attributes or {}),
        sold_channel=sold_channel,
        final_sold_price=final_sold_price,
    )


def _listing(
    channel: ChannelCode,
    status: ListingStatus,
    *,
    remote_listing_id: str | None = "remote-1",
    payload: dict[str, object] | None = None,
) -> ChannelListing:
    return ChannelListing(
        listing_id=f"listing-{channel.value}-{status.value}",
        sku_id="sku-1",
        channel_code=channel,
        account_id="default",
        listed_price_krw=10_000,
        listing_status=status,
        remote_listing_id=remote_listing_id,
        channel_payload=dict(payload or {}),
    )


def test_four_axis_enum_values_match_the_spec() -> None:
    assert {item.value for item in PreparationAxis} == {
        "PHOTOGRAPHED",
        "STUDIO_READY",
        "AI_ANALYZED",
        "LISTING_READY",
    }
    assert {item.value for item in ChannelExposureState} == {
        "UNLISTED",
        "QUEUED",
        "ACTIVE",
        "HIDDEN",
        "SOLD_HERE",
        "REMOVED",
    }
    assert {item.value for item in SaleSettlementAxis} == {
        "UNSOLD",
        "BID_CANDIDATE",
        "SOLD_PENDING_PAYMENT",
        "PAID_CONFIRMED",
        "CANCELLED_RESTOCKED",
    }
    assert {item.value for item in ExceptionAlertFlag} == {
        "BAND_SOLD_BUNJANG_VISIBLE",
        "BUNJANG_HIDDEN_WITHOUT_SALE",
        "DOUBLE_SALE_RISK",
        "SYNC_DRIFT",
    }


def test_normal_listing_keeps_four_axes_independent_and_exception_free() -> None:
    status = compute_sku_four_axis_status(
        _sku(),
        [
            _listing(ChannelCode.BUNJANG, ListingStatus.ACTIVE),
            _listing(ChannelCode.BAND, ListingStatus.RESERVED),
        ],
    )

    assert status.preparation is PreparationAxis.LISTING_READY
    assert status.channel_exposure[ChannelCode.BUNJANG] is ChannelExposureState.ACTIVE
    assert status.channel_exposure[ChannelCode.BAND] is ChannelExposureState.ACTIVE
    assert status.channel_exposure[ChannelCode.FRUITS] is ChannelExposureState.UNLISTED
    assert status.sale_settlement is SaleSettlementAxis.UNSOLD
    assert status.exception_flags == frozenset()
    assert status.has_exception is False
    assert status.is_available_for_sale is True
    assert "판매중" in status.summary_label


def test_band_sold_while_bunjang_is_visible_raises_cross_axis_exception() -> None:
    status = compute_sku_four_axis_status(
        _sku(
            state=SkuState.SOLD,
            sold_channel=ChannelCode.BAND,
            final_sold_price=9_000,
        ),
        [
            _listing(ChannelCode.BUNJANG, ListingStatus.ACTIVE),
            _listing(ChannelCode.BAND, ListingStatus.SOLD_HERE),
        ],
        band_sold_confirmed=True,
    )

    assert status.sale_settlement is SaleSettlementAxis.SOLD_PENDING_PAYMENT
    assert status.channel_exposure[ChannelCode.BUNJANG] is ChannelExposureState.ACTIVE
    assert ExceptionAlertFlag.BAND_SOLD_BUNJANG_VISIBLE in status.exception_flags
    assert status.has_exception is True
    assert status.is_available_for_sale is False
    assert "입금대기" in status.summary_label


def test_bunjang_hidden_without_a_sale_is_flagged() -> None:
    status = compute_sku_four_axis_status(
        _sku(attributes={"bunjang_hidden": True}),
        [_listing(ChannelCode.BUNJANG, ListingStatus.DELISTED)],
    )

    assert status.channel_exposure[ChannelCode.BUNJANG] is ChannelExposureState.HIDDEN
    assert status.sale_settlement is SaleSettlementAxis.UNSOLD
    assert ExceptionAlertFlag.BUNJANG_HIDDEN_WITHOUT_SALE in status.exception_flags
    assert status.has_exception is True


def test_no_show_cancellation_restores_inventory_availability() -> None:
    status = compute_sku_four_axis_status(
        _sku(
            state=SkuState.LISTED,
            sold_channel=ChannelCode.BAND,
            final_sold_price=9_000,
        ),
        [
            _listing(ChannelCode.BUNJANG, ListingStatus.ACTIVE),
            _listing(ChannelCode.BAND, ListingStatus.ACTIVE),
        ],
        cancelled_restocked=True,
    )

    assert status.sale_settlement is SaleSettlementAxis.CANCELLED_RESTOCKED
    assert ExceptionAlertFlag.BAND_SOLD_BUNJANG_VISIBLE not in status.exception_flags
    assert status.exception_flags == frozenset()
    assert status.is_available_for_sale is True
    assert "재고복구" in status.summary_label


def test_double_sale_and_sync_drift_flags_are_detected() -> None:
    double_sale = compute_sku_four_axis_status(
        _sku(
            state=SkuState.SOLD,
            sold_channel=ChannelCode.BAND,
            final_sold_price=9_000,
        ),
        [
            _listing(ChannelCode.BUNJANG, ListingStatus.SOLD_HERE),
            _listing(ChannelCode.BAND, ListingStatus.SOLD_HERE),
        ],
    )
    assert ExceptionAlertFlag.DOUBLE_SALE_RISK in double_sale.exception_flags

    drift = compute_sku_four_axis_status(
        _sku(attributes={"bunjang_sync_dirty": True}),
        [_listing(ChannelCode.BUNJANG, ListingStatus.ACTIVE)],
    )
    assert ExceptionAlertFlag.SYNC_DRIFT in drift.exception_flags


def test_status_dataclass_is_frozen() -> None:
    status = compute_sku_four_axis_status(_sku())
    assert isinstance(status, SkuFourAxisStatus)
    with pytest.raises(FrozenInstanceError):
        status.preparation = PreparationAxis.PHOTOGRAPHED  # type: ignore[misc]


def test_cashflow_service_reexports_all_legacy_symbols() -> None:
    moved_symbols = (
        "BAND_ALLOWED_PRICES",
        "SAME_DAY_TAG",
        "URGENT_SALE_NOTICE",
        "CashflowCandidate",
        "CashflowPolicy",
        "_compute_ai_optimal_price_krw",
        "_compute_band_price_krw",
        "_estimate_garment_weight_kg",
        "_is_band_padding_or_coat",
        "_round_1000",
        "pending_band_daily_sync_slot",
        "summarize_band_sales_by_date",
    )
    for name in moved_symbols:
        assert getattr(cashflow_service, name) is getattr(cashflow_models, name)
        assert name in cashflow_service.__all__

    assert cashflow_service.CashflowService is not None
    assert cashflow_service.CashflowServiceMixin is not None
    assert (
        cashflow_service.reconcile_band_sales_and_hide_bunjang
        is cashflow_reconcile.reconcile_band_sales_and_hide_bunjang
    )
    assert (
        cashflow_service.reconcile_band_sales_and_delete_bunjang
        is cashflow_reconcile.reconcile_band_sales_and_delete_bunjang
    )


def test_cashflow_responsibilities_are_split_across_modules() -> None:
    models_source = Path(cashflow_models.__file__).read_text(encoding="utf-8")
    reconcile_source = Path(cashflow_reconcile.__file__).read_text(encoding="utf-8")
    service_source = Path(cashflow_service.__file__).read_text(encoding="utf-8")

    assert "def _compute_ai_optimal_price_krw" in models_source
    assert "class CashflowPolicy" in models_source
    assert "def _compute_ai_optimal_price_krw" not in service_source
    assert "def _band_eligibility" not in service_source
    assert "def reconcile_band_sales_and_hide_bunjang" in reconcile_source
    assert "normalize_exact_match_title" in reconcile_source
    assert "def _signal_identity" in service_source
    assert "def _compute_band_price_krw" not in service_source
    assert len(service_source.splitlines()) < len(models_source.splitlines()) * 3
