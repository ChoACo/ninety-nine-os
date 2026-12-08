"""Canonical garment-media ordering and studio-cutout replacement (Layer 0).

The catalog standard is:

1. ``FRONT`` (정면)
2. ``BACK`` (후면)
3. ``UPPER`` then ``DETAIL`` (클로즈업)
4. ``TAG`` / ``NECK_TAG`` (목택)
5. ``CARE_LABEL`` / ``CARE_TAG`` (세부택)
6. ``ETC`` followed by ``DEFECT`` and finally ``UNKNOWN`` (기타·하자)

Studio ``STUDIO_SHADOW`` rows are display derivatives of the raw ``FRONT`` /
``BACK`` captures.  The ledger keeps both rows so the workspace can compare the
original with the cutout, but catalog-visible lists (filmstrip, channel uploads)
must contain only the cutout in the original's slot.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path

from nnos.domain.entities import SkuMedia
from nnos.domain.enums import MediaRole, ShotType

# String keys keep this mapping usable by classifier/grouping call sites that
# still carry external aliases such as ``NECK_TAG`` and ``CARE_TAG``.
SHOT_TYPE_PRIORITY: dict[str, int] = {
    ShotType.FRONT.value: 0,
    ShotType.BACK.value: 1,
    ShotType.UPPER.value: 2,
    ShotType.DETAIL.value: 3,
    ShotType.TAG.value: 4,
    "NECK_TAG": 4,
    ShotType.CARE_LABEL.value: 5,
    "CARE_TAG": 5,
    ShotType.ETC.value: 6,
    ShotType.DEFECT.value: 7,
    ShotType.UNKNOWN.value: 8,
}

_UNCLASSIFIED_SHOTS: frozenset[ShotType] = frozenset(
    {ShotType.ETC, ShotType.UNKNOWN}
)
_REPLACEABLE_SHOTS: frozenset[ShotType] = frozenset(
    {ShotType.FRONT, ShotType.BACK}
)


def shot_type_priority(shot_type: ShotType | str | None) -> int:
    """Return the canonical upload order index for a shot type or alias."""
    if shot_type is None:
        return 99
    if isinstance(shot_type, ShotType):
        key = shot_type.value
    else:
        key = str(shot_type).strip().upper()
    return SHOT_TYPE_PRIORITY.get(key, 99)


def standard_media_sort_key(media: SkuMedia) -> tuple[bool, int, int, str]:
    """Prioritize the representative, then persisted order and canonical shot order."""
    return (
        not media.is_primary,
        media.sort_order,
        shot_type_priority(media.shot_type),
        media.media_id,
    )


def sort_media_standard(media: Iterable[SkuMedia]) -> list[SkuMedia]:
    """Return representative-first persisted order with canonical shot tie-breaking."""
    return sorted(media, key=standard_media_sort_key)


def sort_media_persisted(media: Iterable[SkuMedia]) -> list[SkuMedia]:
    """Order ledger rows by their persisted order, honoring an explicit primary.

    Canonical shot ordering is written to ``sort_order`` by intake and studio
    rendering. This projection intentionally honors later operator reordering.
    """
    return sorted(
        media,
        key=lambda item: (
            not item.is_primary,
            item.sort_order,
            item.media_id,
        ),
    )


def _path_stem(path: str) -> str:
    return Path(path).stem.casefold()


def _has_classified_originals(media: Sequence[SkuMedia]) -> bool:
    return any(
        item.media_role == MediaRole.ORIGINAL
        and item.shot_type not in _UNCLASSIFIED_SHOTS
        for item in media
    )


def _matching_shadow(
    original: SkuMedia,
    shadows: Sequence[SkuMedia],
    used_shadow_ids: set[str],
) -> SkuMedia | None:
    available = [
        item
        for item in shadows
        if item.media_id not in used_shadow_ids
        and item.media_role == MediaRole.STUDIO_SHADOW
    ]
    if not available:
        return None
    stem = _path_stem(original.original_path)
    same_shot = [item for item in available if item.shot_type == original.shot_type]
    for item in same_shot:
        if _path_stem(item.original_path) == stem:
            return item
    # A cutout can outlive a manual shot-type correction, so the shared source
    # stem is stronger evidence than the stored shot label.
    for item in available:
        if _path_stem(item.original_path) == stem:
            return item
    return same_shot[0] if same_shot else None


def studio_shadow_original_map(
    media: Sequence[SkuMedia],
) -> dict[str, SkuMedia]:
    """Map ``STUDIO_SHADOW.media_id`` to the raw ``ORIGINAL`` it replaces.

    With unclassified (``ETC``/``UNKNOWN`` only) media the canonical action is
    to keep the existing order and replace the representative slot with the
    cutout.
    """
    items = list(media)
    originals = [item for item in items if item.media_role == MediaRole.ORIGINAL]
    shadows = [item for item in items if item.media_role == MediaRole.STUDIO_SHADOW]
    if not originals or not shadows:
        return {}

    if not _has_classified_originals(items):
        representative = next(
            (item for item in originals if item.is_primary), originals[0]
        )
        cutout = next(
            (item for item in shadows if item.shot_type == ShotType.FRONT),
            next(
                (item for item in shadows if item.shot_type == ShotType.BACK),
                shadows[0],
            ),
        )
        return {cutout.media_id: representative}

    replacements: dict[str, SkuMedia] = {}
    used_shadow_ids: set[str] = set()
    replaceable = [
        item for item in originals if item.shot_type in _REPLACEABLE_SHOTS
    ]
    matched_original_ids: set[str] = set()

    # Resolve unambiguous filename-stem pairs first so one unmatched FRONT
    # cannot steal the cutout that belongs to a later FRONT capture.
    for original in replaceable:
        stem = _path_stem(original.original_path)
        match = next(
            (
                item
                for item in shadows
                if item.media_id not in used_shadow_ids
                and _path_stem(item.original_path) == stem
            ),
            None,
        )
        if match is None:
            continue
        replacements[match.media_id] = original
        used_shadow_ids.add(match.media_id)
        matched_original_ids.add(original.media_id)

    # Same-shot fallback covers renamed/deleted source files.
    for original in replaceable:
        if original.media_id in matched_original_ids:
            continue
        shadow = _matching_shadow(original, shadows, used_shadow_ids)
        if shadow is None:
            continue
        replacements[shadow.media_id] = original
        used_shadow_ids.add(shadow.media_id)
    return replacements


def effective_media(
    media: Sequence[SkuMedia], *, preserve_order: bool = False
) -> list[SkuMedia]:
    """Return catalog-visible media, replacing FRONT/BACK sources in-place.

    Channel projections prioritize the representative and persisted order. The
    workspace opts into ``preserve_order`` so operator-driven manual ordering
    remains visible. ETC/UNKNOWN-only groups always retain persisted order.
    """
    items = list(media)
    classified = _has_classified_originals(items)
    if not any(item.media_role == MediaRole.STUDIO_SHADOW for item in items):
        return (
            sort_media_standard(items)
            if classified and not preserve_order
            else items
        )

    replacements = studio_shadow_original_map(items)
    if not replacements:
        return (
            sort_media_standard(items)
            if classified and not preserve_order
            else items
        )

    ordered = (
        sort_media_standard(items)
        if classified and not preserve_order
        else items
    )
    shadow_by_id = {item.media_id: item for item in items}
    original_to_shadow = {
        source.media_id: shadow_by_id[shadow_id]
        for shadow_id, source in replacements.items()
    }
    paired_shadow_ids = set(replacements)
    hidden_shadow_ids = set(paired_shadow_ids)
    if classified:
        replaceable_shots = {
            item.shot_type
            for item in items
            if item.media_role == MediaRole.ORIGINAL
            and item.shot_type in _REPLACEABLE_SHOTS
        }
        hidden_shadow_ids.update(
            item.media_id
            for item in items
            if item.media_role == MediaRole.STUDIO_SHADOW
            and item.shot_type in replaceable_shots
        )
    if not classified:
        # ETC-only groups have exactly one representative cutout; stale extra
        # cutouts stay in the ledger but must not create duplicate slots.
        hidden_shadow_ids = {
            item.media_id
            for item in ordered
            if item.media_role == MediaRole.STUDIO_SHADOW
        }

    visible: list[SkuMedia] = []
    for item in ordered:
        if item.media_role == MediaRole.STUDIO_SHADOW and item.media_id in hidden_shadow_ids:
            continue
        replacement = original_to_shadow.get(item.media_id)
        visible.append(replacement if replacement is not None else item)
    return visible


def standard_media_sort_orders(media: Sequence[SkuMedia]) -> dict[str, int]:
    """Assign canonical ``sort_order`` values while keeping cutouts in source slots."""
    items = list(media)
    # Persisted intake/studio order remains canonical by shot type; channel
    # projections use ``sort_media_standard`` to honor operator primary/order.
    def canonical_key(item: SkuMedia) -> tuple[int, int, str]:
        return (
            shot_type_priority(item.shot_type),
            item.sort_order,
            item.media_id,
        )

    originals = sorted(
        (item for item in items if item.media_role == MediaRole.ORIGINAL),
        key=canonical_key,
    )
    orders = {item.media_id: index for index, item in enumerate(originals)}
    for shadow_id, source in studio_shadow_original_map(items).items():
        if source.media_id in orders:
            orders[shadow_id] = orders[source.media_id]
    remaining = sorted(
        (item for item in items if item.media_id not in orders),
        key=canonical_key,
    )
    next_order = len(originals)
    for item in remaining:
        orders[item.media_id] = next_order
        next_order += 1
    return orders


__all__ = [
    "SHOT_TYPE_PRIORITY",
    "effective_media",
    "shot_type_priority",
    "sort_media_persisted",
    "sort_media_standard",
    "standard_media_sort_key",
    "standard_media_sort_orders",
    "studio_shadow_original_map",
]
