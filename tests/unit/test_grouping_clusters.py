from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw

from nnos.intelligence.grouping import (
    _merge_small_groups,
    capture_time_for_path,
    group_images_by_capture_time,
)


def _write_garment_photo(path: Path, product_index: int, shot_index: int) -> Path:
    colors = (
        (180, 35, 45),
        (35, 90, 175),
        (45, 145, 75),
        (160, 110, 30),
        (120, 55, 150),
    )
    color = colors[product_index % len(colors)]
    image = Image.new("RGB", (120, 160), (220, 218, 210))
    draw = ImageDraw.Draw(image)
    if shot_index % 5 == 4:
        # Close label/detail view: it differs in composition but remains part
        # of the same product burst.
        draw.rectangle((26, 34, 94, 126), fill=color)
        draw.rectangle((42, 55, 78, 92), fill=(245, 240, 220))
    else:
        draw.polygon(
            ((35, 24), (85, 24), (108, 142), (12, 142)),
            fill=color,
        )
        draw.rectangle((47, 45, 73, 58), fill=(235, 230, 215))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return path


def _dated_path(folder: Path, captured_at: datetime) -> Path:
    return folder / f"{captured_at:%Y%m%d_%H%M%S}.jpg"


def test_splits_fast_consecutive_garment_shoots_using_time_and_visuals(
    tmp_path: Path,
) -> None:
    start = datetime(2026, 11, 30, 17, 46, 58)
    product_shots = (6, 7, 6, 7)
    within_product_intervals = (7, 11, 5, 9)
    change_intervals = (65, 70, 63)
    paths: list[Path] = []
    captured_at = start

    for product_index, shot_count in enumerate(product_shots):
        for shot_index in range(shot_count):
            paths.append(
                _write_garment_photo(
                    _dated_path(tmp_path, captured_at), product_index, shot_index
                )
            )
            if shot_index + 1 < shot_count:
                captured_at += timedelta(
                    seconds=within_product_intervals[
                        (shot_index + product_index) % len(within_product_intervals)
                    ]
                )
        if product_index + 1 < len(product_shots):
            captured_at += timedelta(seconds=change_intervals[product_index])

    groups = group_images_by_capture_time(reversed(paths))

    assert [len(group) for group in groups] == list(product_shots)
    assert [group[0].name for group in groups] == [
        paths[0].name,
        paths[6].name,
        paths[13].name,
        paths[19].name,
    ]


def test_only_a_conspicuous_time_outlier_splits_unclassified_photos(tmp_path: Path) -> None:
    start = datetime(2026, 11, 30, 18, 0, 0)
    elapsed_seconds = (0, 8, 70, 78, 86)
    paths: list[Path] = []
    for index, elapsed in enumerate(elapsed_seconds):
        captured_at = start + timedelta(seconds=elapsed)
        product_index = 0 if index < 2 else 1 if index == 2 else 2
        paths.append(
            _write_garment_photo(
                _dated_path(tmp_path, captured_at), product_index, index
            )
        )

    groups = group_images_by_capture_time(paths)

    # A conspicuous time outlier starts the next product; a one-shot remainder
    # without another confirmed boundary stays attached to that new product.
    assert [len(group) for group in groups] == [2, 3]


def test_one_or_two_photo_unprotected_fragments_merge_to_closest_group(
    tmp_path: Path,
) -> None:
    photos = [
        _write_garment_photo(tmp_path / f"fragment-{index}.jpg", index, index)
        for index in range(5)
    ]
    merged = _merge_small_groups(
        [[photos[0], photos[1], photos[2]], [photos[3]], [photos[4]]],
        [10.0, 2.0],
        [False, False],
    )

    assert [[path.name for path in group] for group in merged] == [
        ["fragment-0.jpg", "fragment-1.jpg", "fragment-2.jpg", "fragment-3.jpg", "fragment-4.jpg"]
    ]


def test_front_shot_starts_a_product_and_media_order_uses_shot_priority(
    tmp_path: Path,
) -> None:
    start = datetime(2026, 12, 1, 10, 0, 0)
    types = (
        "DETAIL",
        "FRONT",
        "BACK",
        "UPPER",
        "DEFECT",
        "ETC",
        "TAG",
        "CARE_LABEL",
        "FRONT",
    )
    paths = [
        _write_garment_photo(
            _dated_path(tmp_path, start + timedelta(seconds=index * 2)),
            product_index=0 if index < 8 else 1,
            shot_index=index,
        )
        for index in range(len(types))
    ]
    shot_types = {str(path): shot_type for path, shot_type in zip(paths, types, strict=True)}

    groups = group_images_by_capture_time(paths, shot_types=shot_types)

    assert [[path.name for path in group] for group in groups] == [
        [paths[index].name for index in (1, 2, 3, 0, 6, 7, 5, 4)],
        [paths[8].name],
    ]


def test_numeric_filenames_stay_in_number_order_despite_capture_gaps(
    tmp_path: Path,
) -> None:
    paths = [
        _write_garment_photo(tmp_path / f"{index:02d}.jpg", index, index)
        for index in (1, 2, 3, 4)
    ]
    for index, path in enumerate(paths):
        image = Image.open(path)
        exif = image.getexif()
        exif[36867] = f"2026:12:01 1{index}:00:00"
        image.save(path, exif=exif)

    groups = group_images_by_capture_time(reversed(paths))

    assert [[path.name for path in group] for group in groups] == [
        ["01.jpg", "02.jpg", "03.jpg", "04.jpg"]
    ]


def test_filename_capture_time_takes_precedence_over_exif(tmp_path: Path) -> None:
    path = _write_garment_photo(tmp_path / "20261203_161259.jpg", 0, 0)
    image = Image.open(path)
    exif = image.getexif()
    exif[36867] = "2026:12:04 12:00:00"
    image.save(path, exif=exif)

    assert capture_time_for_path(path) == "2026-12-03T16:12:59+00:00"


def test_captured_times_split_uuid_media_with_identical_mtimes(
    tmp_path: Path,
) -> None:
    start = datetime(2026, 12, 3, 16, 12, 0, tzinfo=UTC)
    paths = [
        _write_garment_photo(
            tmp_path / f"550e8400-e29b-41d4-a716-4466554400{index:02d}.jpg",
            index // 3,
            index,
        )
        for index in range(6)
    ]
    timestamps = [
        start + timedelta(seconds=offset)
        for offset in (0, 5, 10, 100, 105, 110)
    ]
    shared_mtime = 1_700_000_000
    for path in paths:
        os.utime(path, (shared_mtime, shared_mtime))
    captured_times = dict(zip(paths, timestamps, strict=True))

    groups = group_images_by_capture_time(paths, captured_times=captured_times)

    assert [[path.name for path in group] for group in groups] == [
        [path.name for path in paths[:3]],
        [path.name for path in paths[3:]],
    ]
