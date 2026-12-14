"""Bunjang service facade composing modular domain mixins (PR-78)."""

from __future__ import annotations

from .bunjang import (
    BunjangCommonMixin,
    BunjangLifecycleMixin,
    BunjangPublishMixin,
    BunjangSyncMixin,
    _normalize_similarity_title,
    _title_similarity_metrics,
    kst_now,
)


class BunjangServiceMixin(
    BunjangPublishMixin,
    BunjangSyncMixin,
    BunjangLifecycleMixin,
    BunjangCommonMixin,
):
    """Composed Bunjang runtime mixin preserving 100% backward compatibility."""


__all__ = [
    "BunjangServiceMixin",
    "_normalize_similarity_title",
    "_title_similarity_metrics",
    "kst_now",
]
