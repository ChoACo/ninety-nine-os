from __future__ import annotations

from pathlib import Path

from nnos.domain.entities import SkuMedia
from nnos.domain.enums import MediaRole, ShotType
from nnos.domain.media_order import (
    effective_media,
    shot_type_priority,
    sort_media_standard,
    standard_media_sort_orders,
    studio_shadow_original_map,
)


def _media(
    media_id: str,
    shot_type: ShotType,
    *,
    sort_order: int = 0,
    role: MediaRole = MediaRole.ORIGINAL,
    filename: str | None = None,
    is_primary: bool = False,
) -> SkuMedia:
    path = Path("media") / (filename or f"{media_id}.jpg")
    return SkuMedia(
        media_id=media_id,
        sku_id="sku-test",
        sort_order=sort_order,
        shot_type=shot_type,
        original_path=str(path),
        original_sha256=media_id.ljust(64, "0")[:64],
        media_role=role,
        studio_path=str(path) if role != MediaRole.ORIGINAL else None,
        is_primary=is_primary,
    )


def test_standard_priority_places_etc_before_defect_and_unknown_last() -> None:
    assert [
        shot_type_priority(shot)
        for shot in (
            ShotType.FRONT,
            ShotType.BACK,
            ShotType.UPPER,
            ShotType.DETAIL,
            ShotType.TAG,
            "NECK_TAG",
            ShotType.CARE_LABEL,
            "CARE_TAG",
            ShotType.ETC,
            ShotType.DEFECT,
            ShotType.UNKNOWN,
        )
    ] == [0, 1, 2, 3, 4, 4, 5, 5, 6, 7, 8]


def test_sort_media_standard_prioritizes_primary_then_persisted_order() -> None:
    media = [
        _media("defect", ShotType.DEFECT, sort_order=2),
        _media("detail-new", ShotType.DETAIL, sort_order=5),
        _media("front", ShotType.FRONT, sort_order=4),
        _media("etc", ShotType.ETC, sort_order=1),
        _media("detail-old", ShotType.DETAIL, sort_order=3),
        _media("back", ShotType.BACK, sort_order=0),
    ]

    assert [item.media_id for item in sort_media_standard(media)] == [
        "back",
        "etc",
        "defect",
        "detail-old",
        "front",
        "detail-new",
    ]


def test_standard_sort_keeps_primary_studio_vton_first() -> None:
    primary_vton = _media(
        "primary-vton",
        ShotType.FRONT,
        sort_order=0,
        role=MediaRole.STUDIO_VTON,
        is_primary=True,
    )
    ordered_vton = _media(
        "ordered-vton",
        ShotType.BACK,
        sort_order=0,
        role=MediaRole.STUDIO_VTON,
    )
    later_original = _media("later-original", ShotType.FRONT, sort_order=1)

    assert [
        item.media_id for item in sort_media_standard([later_original, ordered_vton, primary_vton])
    ] == ["primary-vton", "ordered-vton", "later-original"]


def test_effective_media_replaces_front_and_back_with_matching_cutouts() -> None:
    original_front = _media(
        "original-front",
        ShotType.FRONT,
        sort_order=0,
        filename="000_front.jpg",
        is_primary=True,
    )
    original_back = _media(
        "original-back",
        ShotType.BACK,
        sort_order=1,
        filename="001_back.jpg",
    )
    shadow_front = _media(
        "studio-front",
        ShotType.FRONT,
        sort_order=0,
        role=MediaRole.STUDIO_SHADOW,
        filename="000_front.jpg",
    )
    shadow_back = _media(
        "studio-back",
        ShotType.BACK,
        sort_order=1,
        role=MediaRole.STUDIO_SHADOW,
        filename="001_back.jpg",
    )
    other = [
        _media("upper", ShotType.UPPER, sort_order=2),
        _media("detail", ShotType.DETAIL, sort_order=3),
        _media("tag", ShotType.TAG, sort_order=4),
        _media("care", ShotType.CARE_LABEL, sort_order=5),
        _media("etc", ShotType.ETC, sort_order=6),
        _media("defect", ShotType.DEFECT, sort_order=7),
    ]

    media = [original_front, original_back, shadow_front, shadow_back, *other]

    assert studio_shadow_original_map(media) == {
        "studio-front": original_front,
        "studio-back": original_back,
    }
    assert [item.media_id for item in effective_media(media)] == [
        "studio-front",
        "studio-back",
        "upper",
        "detail",
        "tag",
        "care",
        "etc",
        "defect",
    ]


def test_effective_media_falls_back_to_same_shot_when_cutout_stem_differs() -> None:
    original = _media(
        "original-front",
        ShotType.FRONT,
        filename="front-original.jpg",
        is_primary=True,
    )
    shadow = _media(
        "studio-front",
        ShotType.FRONT,
        role=MediaRole.STUDIO_SHADOW,
        filename="front-studio.jpg",
    )

    assert [item.media_id for item in effective_media([original, shadow])] == [
        "studio-front"
    ]


def test_effective_media_etc_only_preserves_order_and_replaces_primary_slot() -> None:
    first = _media(
        "first", ShotType.ETC, sort_order=5, filename="first.jpg", is_primary=True
    )
    second = _media("second", ShotType.ETC, sort_order=2, filename="second.jpg")
    third = _media("third", ShotType.ETC, sort_order=7, filename="third.jpg")
    shadow = _media(
        "studio",
        ShotType.ETC,
        role=MediaRole.STUDIO_SHADOW,
        filename="first.jpg",
    )

    assert [item.media_id for item in effective_media([first, second, third, shadow])] == [
        "studio",
        "second",
        "third",
    ]


def test_standard_media_sort_orders_keep_cutout_and_source_in_the_same_slot() -> None:
    original_front = _media(
        "original-front",
        ShotType.FRONT,
        sort_order=5,
        filename="000_front.jpg",
        is_primary=True,
    )
    original_back = _media(
        "original-back",
        ShotType.BACK,
        sort_order=9,
        filename="001_back.jpg",
    )
    shadow_front = _media(
        "studio-front",
        ShotType.FRONT,
        sort_order=0,
        role=MediaRole.STUDIO_SHADOW,
        filename="000_front.jpg",
    )
    detail = _media("detail", ShotType.DETAIL, sort_order=1)

    orders = standard_media_sort_orders(
        [original_front, original_back, shadow_front, detail]
    )

    assert orders == {
        "original-front": 0,
        "original-back": 1,
        "detail": 2,
        "studio-front": 0,
    }
