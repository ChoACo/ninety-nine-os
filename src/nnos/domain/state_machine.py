"""Pure SKU lifecycle state machine and invariant enforcement (Layer 0).

Canonical flow:
    SOURCED -> PHOTOGRAPHED -> ANALYZED -> LISTED -> ROTATING -> SOLD | LIQUIDATED
"""

from __future__ import annotations

from collections.abc import Mapping

from nnos.domain.enums import TERMINAL_SKU_STATES, ChannelCode, SkuState


class DomainInvariantError(ValueError):
    """Base error for domain rule violations."""


class InvalidStateTransitionError(DomainInvariantError):
    """Raised when an illegal SKU state transition is attempted."""

    def __init__(
        self,
        from_state: SkuState,
        to_state: SkuState,
        *,
        sku_id: str = "",
        reason: str = "",
    ) -> None:
        self.sku_id = sku_id
        self.from_state = from_state
        self.to_state = to_state
        prefix = f"[sku={sku_id}] " if sku_id else ""
        suffix = f" ({reason})" if reason else ""
        super().__init__(
            f"{prefix}Illegal SKU transition {from_state.value} -> {to_state.value}{suffix}"
        )


# Deterministic state transition graph.
# - Forward progression requires SOURCED -> PHOTOGRAPHED -> ANALYZED -> (LISTED | ROTATING).
# - LISTED and ROTATING may transition between each other and terminate in SOLD or LIQUIDATED.
# - Any pre-sale state may terminate directly in LIQUIDATED (e.g., severe defect / batch write-off).
# - SOLD has explicit audited sale-recovery edges; LIQUIDATED remains absorbing.
ALLOWED_SKU_TRANSITIONS: Mapping[SkuState, frozenset[SkuState]] = {
    SkuState.SOURCED: frozenset({SkuState.PHOTOGRAPHED, SkuState.LIQUIDATED}),
    SkuState.PHOTOGRAPHED: frozenset({SkuState.ANALYZED, SkuState.LIQUIDATED}),
    SkuState.ANALYZED: frozenset(
        {SkuState.LISTED, SkuState.ROTATING, SkuState.LIQUIDATED}
    ),
    SkuState.LISTED: frozenset(
        {SkuState.ROTATING, SkuState.SOLD, SkuState.LIQUIDATED}
    ),
    SkuState.ROTATING: frozenset(
        {SkuState.LISTED, SkuState.SOLD, SkuState.LIQUIDATED}
    ),
    SkuState.SOLD: frozenset({SkuState.LISTED, SkuState.READY}),
    SkuState.LIQUIDATED: frozenset(),
}


def is_terminal_state(state: SkuState) -> bool:
    """Return True if the SKU state is final and immutable."""
    return state in TERMINAL_SKU_STATES


def can_transition(from_state: SkuState, to_state: SkuState) -> bool:
    """Return True iff transitioning from ``from_state`` to ``to_state`` is valid."""
    allowed = ALLOWED_SKU_TRANSITIONS.get(from_state, frozenset())
    return to_state in allowed


def validate_transition(
    from_state: SkuState,
    to_state: SkuState,
    *,
    sku_id: str = "",
    allow_sale_recovery: bool = False,
) -> None:
    """Validate a state transition or raise ``InvalidStateTransitionError``."""
    if from_state in TERMINAL_SKU_STATES and not (
        allow_sale_recovery
        and from_state is SkuState.SOLD
        and to_state in ALLOWED_SKU_TRANSITIONS[SkuState.SOLD]
    ):
        raise InvalidStateTransitionError(
            from_state,
            to_state,
            sku_id=sku_id,
            reason=f"{from_state.value} is an immutable terminal state",
        )
    if not can_transition(from_state, to_state):
        raise InvalidStateTransitionError(
            from_state,
            to_state,
            sku_id=sku_id,
            reason="transition not permitted by SKU lifecycle graph",
        )


def validate_sold_invariants(
    *,
    final_sold_price: int | None,
    sold_channel: ChannelCode | str | None,
    sku_id: str = "",
) -> ChannelCode:
    """Enforce mandatory invariants whenever a SKU enters ``SkuState.SOLD``."""
    prefix = f"[sku={sku_id}] " if sku_id else ""
    if final_sold_price is None or not isinstance(final_sold_price, int) or isinstance(
        final_sold_price, bool
    ):
        raise DomainInvariantError(
            f"{prefix}final_sold_price must be an integer KRW amount"
        )
    if final_sold_price < 0:
        raise DomainInvariantError(
            f"{prefix}final_sold_price cannot be negative: {final_sold_price}"
        )
    if sold_channel is None or not str(sold_channel).strip():
        raise DomainInvariantError(f"{prefix}sold_channel is required for SOLD state")
    try:
        return (
            sold_channel
            if isinstance(sold_channel, ChannelCode)
            else ChannelCode(str(sold_channel).strip().lower())
        )
    except ValueError as exc:
        raise DomainInvariantError(
            f"{prefix}Unsupported sold_channel: {sold_channel!r}"
        ) from exc
