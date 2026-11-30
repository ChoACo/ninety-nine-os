"""Typed exceptions shared by ledger repositories and the unit of work."""

from __future__ import annotations


class LedgerError(RuntimeError):
    """Base error for SSOT ledger operations."""


class SkuNotFoundError(LedgerError):
    """Raised when a target SKU ID does not exist in ``skus``."""


class OptimisticLockError(LedgerError):
    """Raised when ``lock_version`` changed concurrently."""


class InventoryAlreadyLockedError(OptimisticLockError):
    """Raised when a SKU is already in a terminal state (SOLD / LIQUIDATED)."""


class DuplicateContentUidError(LedgerError):
    """Raised when a SKU insert reuses an existing ``content_uid``."""


class DuplicateSkuCodeError(LedgerError):
    """Raised when a SKU insert reuses an existing ``sku_code``."""


class DuplicateMediaError(LedgerError):
    """Raised when the same media digest is added twice for a SKU role."""


class ListingNotFoundError(LedgerError):
    """Raised when a channel listing ID does not exist."""


class InvalidListingTransitionError(LedgerError):
    """Raised when a listing status transition is not allowed."""


class BandRotationNotFoundError(LedgerError):
    """Raised when ``band_rotation_state`` has no row for the SKU."""


class OutboxJobNotFoundError(LedgerError):
    """Raised when an outbox job ID does not exist."""


class OutboxJobStateError(LedgerError):
    """Raised when an outbox job is mutated from an invalid state."""


class CheckpointNotFoundError(LedgerError):
    """Raised when a scheduler checkpoint row does not exist."""
