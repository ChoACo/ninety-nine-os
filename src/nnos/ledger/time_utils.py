"""KST timestamp helpers for ledger repositories."""

from __future__ import annotations

from datetime import datetime, timedelta

from nnos.domain.entities import KST, kst_now


def as_kst(value: datetime | str | None = None) -> datetime:
    """Coerce a datetime or ISO-8601 string to an aware KST datetime."""
    if value is None:
        return kst_now()
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST)


def kst_iso(value: datetime | str | None = None) -> str:
    """Render a datetime or ISO-8601 string as millisecond-precision KST ISO."""
    return as_kst(value).isoformat(timespec="milliseconds")


def kst_iso_after(value: datetime | str | None, *, seconds: float) -> str:
    """Render ``value + seconds`` as millisecond-precision KST ISO."""
    return (as_kst(value) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")
