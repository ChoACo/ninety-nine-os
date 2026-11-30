from __future__ import annotations

import pytest

from nnos.domain.enums import ChannelCode, SkuState
from nnos.domain.state_machine import (
    DomainInvariantError,
    InvalidStateTransitionError,
    can_transition,
    is_terminal_state,
    validate_sold_invariants,
    validate_transition,
)


def test_canonical_lifecycle_transitions_succeed() -> None:
    canonical_chain = [
        (SkuState.SOURCED, SkuState.PHOTOGRAPHED),
        (SkuState.PHOTOGRAPHED, SkuState.ANALYZED),
        (SkuState.ANALYZED, SkuState.LISTED),
        (SkuState.LISTED, SkuState.ROTATING),
        (SkuState.ROTATING, SkuState.SOLD),
    ]
    for from_state, to_state in canonical_chain:
        assert can_transition(from_state, to_state) is True
        validate_transition(from_state, to_state, sku_id="sku_001")


@pytest.mark.parametrize(
    ("from_state", "to_state"),
    [
        (SkuState.ANALYZED, SkuState.ROTATING),
        (SkuState.ROTATING, SkuState.LISTED),
        (SkuState.LISTED, SkuState.SOLD),
        (SkuState.SOURCED, SkuState.LIQUIDATED),
        (SkuState.PHOTOGRAPHED, SkuState.LIQUIDATED),
        (SkuState.ANALYZED, SkuState.LIQUIDATED),
        (SkuState.LISTED, SkuState.LIQUIDATED),
        (SkuState.ROTATING, SkuState.LIQUIDATED),
    ],
)
def test_supported_operational_transitions_succeed(
    from_state: SkuState, to_state: SkuState
) -> None:
    assert can_transition(from_state, to_state) is True
    validate_transition(from_state, to_state)


@pytest.mark.parametrize(
    ("from_state", "to_state"),
    [
        # Skipping required intake steps
        (SkuState.SOURCED, SkuState.ANALYZED),
        (SkuState.SOURCED, SkuState.LISTED),
        (SkuState.SOURCED, SkuState.SOLD),
        (SkuState.PHOTOGRAPHED, SkuState.LISTED),
        (SkuState.PHOTOGRAPHED, SkuState.SOLD),
        (SkuState.ANALYZED, SkuState.SOLD),
        # Backward regressions
        (SkuState.PHOTOGRAPHED, SkuState.SOURCED),
        (SkuState.ANALYZED, SkuState.PHOTOGRAPHED),
        (SkuState.LISTED, SkuState.ANALYZED),
        (SkuState.ROTATING, SkuState.PHOTOGRAPHED),
        # Self-transitions
        (SkuState.SOURCED, SkuState.SOURCED),
        (SkuState.LISTED, SkuState.LISTED),
    ],
)
def test_illegal_skips_and_regressions_raise(
    from_state: SkuState, to_state: SkuState
) -> None:
    assert can_transition(from_state, to_state) is False
    with pytest.raises(InvalidStateTransitionError) as exc_info:
        validate_transition(from_state, to_state, sku_id="sku_bad")
    assert exc_info.value.from_state == from_state
    assert exc_info.value.to_state == to_state
    assert "sku_bad" in str(exc_info.value)


@pytest.mark.parametrize("terminal", [SkuState.SOLD, SkuState.LIQUIDATED])
@pytest.mark.parametrize("target", list(SkuState))
def test_terminal_states_are_strictly_immutable(
    terminal: SkuState, target: SkuState
) -> None:
    assert is_terminal_state(terminal) is True
    assert can_transition(terminal, target) is False
    with pytest.raises(InvalidStateTransitionError, match="immutable terminal state"):
        validate_transition(terminal, target, sku_id="sku_term")


def test_sold_invariants_enforce_integer_krw_and_valid_channel() -> None:
    assert (
        validate_sold_invariants(final_sold_price=15_000, sold_channel="band")
        == ChannelCode.BAND
    )
    assert (
        validate_sold_invariants(final_sold_price=0, sold_channel=ChannelCode.BUNJANG)
        == ChannelCode.BUNJANG
    )

    with pytest.raises(DomainInvariantError, match="cannot be negative"):
        validate_sold_invariants(final_sold_price=-1000, sold_channel="band")

    with pytest.raises(DomainInvariantError, match="integer KRW"):
        validate_sold_invariants(final_sold_price=None, sold_channel="band")

    with pytest.raises(DomainInvariantError, match="integer KRW"):
        validate_sold_invariants(final_sold_price=True, sold_channel="band")

    with pytest.raises(DomainInvariantError, match="sold_channel is required"):
        validate_sold_invariants(final_sold_price=8000, sold_channel="")

    with pytest.raises(DomainInvariantError, match="Unsupported sold_channel"):
        validate_sold_invariants(final_sold_price=8000, sold_channel="ebay")
