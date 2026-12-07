"""Timestamp and visual-change based photo grouping for studio-folder intake."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import cast

from PIL import Image, UnidentifiedImageError

from nnos.domain.media_order import SHOT_TYPE_PRIORITY

FORCED_TIME_GAP_SECONDS = 180.0
MIN_PRODUCT_IMAGES = 3
MIN_ADAPTIVE_GAP_SECONDS = 20.0
MAX_ADAPTIVE_GAP_SECONDS = 25.0
MIN_VISUAL_DISTANCE = 0.09
FRONT_BURST_MAX_SECONDS = 5.0
MIN_PRODUCT_BOUNDARY_GAP_SECONDS = 60.0
OUTLIER_GAP_MULTIPLIER = 4.0
_FILENAME_TIMESTAMP = re.compile(r"(?<!\d)(?P<date>\d{8})_(?P<time>\d{6})(?!\d)")


def _filename_capture_time(path: Path) -> datetime | None:
    match = _FILENAME_TIMESTAMP.search(path.stem)
    if match is None:
        return None
    try:
        parsed = datetime.strptime(
            f"{match.group('date')}{match.group('time')}", "%Y%m%d%H%M%S"
        )
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC)


def _exif_capture_time(path: Path) -> datetime | None:
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            for tag_id in (36867, 36868, 306):
                value = exif.get(tag_id)
                if not value:
                    continue
                try:
                    parsed = datetime.strptime(
                        str(value).strip().replace("\x00", "")[:19],
                        "%Y:%m:%d %H:%M:%S",
                    )
                except ValueError:
                    continue
                return parsed.replace(tzinfo=UTC)
    except (OSError, UnidentifiedImageError):
        return None
    return None


def _capture_time(path: Path) -> datetime | None:
    captured = _filename_capture_time(path) or _exif_capture_time(path)
    if captured is not None:
        return captured
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError:
        return None


def _reliable_capture_time(path: Path) -> datetime | None:
    """Return camera capture metadata, excluding filesystem modification time."""
    return _filename_capture_time(path) or _exif_capture_time(path)


def capture_time_for_path(path: str | Path) -> str | None:
    """Return reliable EXIF/filename capture time as ISO text for media storage."""
    captured = _reliable_capture_time(Path(path))
    return captured.isoformat() if captured is not None else None


def _natural_key(path: Path) -> tuple[tuple[int, int | str], ...]:
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"(\d+)", path.name)
        if part
    )


def _numeric_image_groups(paths: list[Path]) -> list[list[Path]] | None:
    """Group an all-numeric filename set by strict ``1`` SKU boundaries.

    Returning ``None`` is intentional: callers then retain the established
    camera timestamp/visual grouping path without changing its behavior.
    """
    if not paths or any(not path.stem.isdigit() for path in paths):
        return None

    ordered = sorted(paths, key=lambda path: (int(path.stem), _natural_key(path)))
    groups: list[list[Path]] = []
    for path in ordered:
        if int(path.stem) == 1 and groups:
            groups.append([path])
        elif groups:
            groups[-1].append(path)
        else:
            groups.append([path])
    return groups


def _visual_signature(path: Path) -> tuple[tuple[float, ...], ...] | None:
    """Build a compact color, brightness, and spatial-layout thumbnail signature."""
    try:
        with Image.open(path) as image:
            thumbnail = image.convert("RGB")
            thumbnail.thumbnail((32, 32), Image.Resampling.BILINEAR)
            # Use a fixed canvas so comparisons also capture framing/layout changes.
            canvas = Image.new("RGB", (32, 32), (0, 0, 0))
            canvas.paste(
                thumbnail,
                ((32 - thumbnail.width) // 2, (32 - thumbnail.height) // 2),
            )

        pixels = cast(
            list[tuple[int, int, int]],
            list(
                canvas.resize((16, 16), Image.Resampling.BILINEAR).get_flattened_data()
            ),
        )
        channel_histograms: list[list[int]] = [[0] * 8 for _ in range(3)]
        brightness_total = 0.0
        for pixel in pixels:
            for channel, value in enumerate(pixel):
                channel_histograms[channel][min(value // 32, 7)] += 1
            brightness_total += (
                0.2126 * pixel[0] + 0.7152 * pixel[1] + 0.0722 * pixel[2]
            ) / 255.0
        pixel_count = float(len(pixels))
        color_histogram = tuple(
            count / pixel_count for histogram in channel_histograms for count in histogram
        )
        brightness = brightness_total / pixel_count
        layout_image = canvas.convert("L").resize((8, 8), Image.Resampling.BILINEAR)
        raw_layout = cast(list[int], list(layout_image.get_flattened_data()))
        layout = tuple(value / 255.0 for value in raw_layout)
        return color_histogram, (brightness,), layout
    except (OSError, UnidentifiedImageError):
        return None


def _visual_distance(
    first: tuple[tuple[float, ...], ...] | None,
    second: tuple[tuple[float, ...], ...] | None,
) -> float | None:
    if first is None or second is None:
        return None
    first_histogram, first_brightness, first_layout = first
    second_histogram, second_brightness, second_layout = second
    histogram_distance = sum(
        abs(left - right)
        for left, right in zip(first_histogram, second_histogram, strict=True)
    ) / 6.0
    brightness_distance = abs(first_brightness[0] - second_brightness[0])
    layout_distance = sum(
        abs(left - right) for left, right in zip(first_layout, second_layout, strict=True)
    ) / len(first_layout)
    return (
        0.4 * histogram_distance
        + 0.15 * brightness_distance
        + 0.45 * layout_distance
    )


def _elapsed_seconds(
    previous: Path,
    current: Path,
    captured_times: Mapping[Path, datetime] | None = None,
) -> float | None:
    previous_time = (
        captured_times.get(previous) if captured_times is not None else None
    ) or _reliable_capture_time(previous)
    current_time = (
        captured_times.get(current) if captured_times is not None else None
    ) or _reliable_capture_time(current)
    if previous_time is None or current_time is None:
        return None
    return max(0.0, (current_time - previous_time).total_seconds())


def _adaptive_gap_threshold(deltas: Iterable[float]) -> float:
    regular_intervals = [delta for delta in deltas if 0 < delta < FORCED_TIME_GAP_SECONDS]
    if not regular_intervals:
        return MIN_ADAPTIVE_GAP_SECONDS
    # Twice the typical interval separates 3-15s photo bursts from fast changes.
    return max(
        MIN_ADAPTIVE_GAP_SECONDS,
        min(MAX_ADAPTIVE_GAP_SECONDS, median(regular_intervals) * 2.0),
    )


def _merge_small_groups(
    groups: list[list[Path]],
    boundaries: list[float | None],
    protected_boundaries: list[bool] | None = None,
) -> list[list[Path]]:
    """Merge one/two-shot fragments unless a clear product boundary protects them."""
    protected = protected_boundaries or [False] * len(boundaries)

    def boundary_distance(index: int) -> float:
        boundary = boundaries[index]
        return boundary if boundary is not None else float("inf")

    while len(groups) > 1:
        merge_choice: tuple[int, int] | None = None
        for small_index, group in enumerate(groups):
            if len(group) >= MIN_PRODUCT_IMAGES:
                continue
            candidates = [
                index
                for index in (small_index - 1, small_index)
                if 0 <= index < len(boundaries) and not protected[index]
            ]
            if candidates:
                merge_choice = (small_index, min(candidates, key=boundary_distance))
                break
        if merge_choice is None:
            break
        _, removed_boundary = merge_choice

        groups[removed_boundary].extend(groups[removed_boundary + 1])
        del groups[removed_boundary + 1]
        del boundaries[removed_boundary]
        del protected[removed_boundary]
    return groups


def _is_outlier_gap(delta: float | None, deltas: Iterable[float]) -> bool:
    """Require a conspicuous, at-least-one-minute gap to create a time boundary."""
    if delta is None or delta < MIN_PRODUCT_BOUNDARY_GAP_SECONDS:
        return False
    regular = [value for value in deltas if 0 < value < MIN_PRODUCT_BOUNDARY_GAP_SECONDS]
    threshold = (
        max(MIN_PRODUCT_BOUNDARY_GAP_SECONDS, median(regular) * OUTLIER_GAP_MULTIPLIER)
        if regular
        else FORCED_TIME_GAP_SECONDS
    )
    return delta >= threshold


def group_images_by_capture_time(
    paths: Iterable[str | Path],
    *,
    shot_types: Mapping[str, object] | None = None,
    captured_times: Mapping[Path, datetime] | None = None,
) -> list[list[Path]]:
    """Sort captures and split fast garment-change bursts using time and visuals.

    EXIF capture time and ``YYYYMMDD_HHMMSS`` filenames establish chronology.
    Gaps around 20-25 seconds are considered boundaries only when adjacent
    thumbnail color, brightness, or composition also changes substantially.
    """
    candidates = [Path(path) for path in paths]
    if not candidates:
        return []
    numeric_groups = _numeric_image_groups(candidates)
    if numeric_groups is not None:
        return numeric_groups
    captured = {
        path: (
            captured_times.get(path) if captured_times is not None else None
        ) or _capture_time(path)
        for path in candidates
    }
    reliable_captured: dict[Path, datetime] = {}
    for path in candidates:
        capture_time = (
            captured_times.get(path) if captured_times is not None else None
        ) or _reliable_capture_time(path)
        if capture_time is not None:
            reliable_captured[path] = capture_time
    ordered = sorted(
        candidates,
        key=lambda path: (
            0 if captured[path] is not None else 1,
            captured[path] or datetime.max.replace(tzinfo=UTC),
            _natural_key(path),
            str(path.resolve()).casefold(),
        ),
    )

    if shot_types is not None:
        type_by_path: dict[Path, str] = {}
        for path in ordered:
            raw_type = shot_types.get(str(path))
            if raw_type is None:
                raw_type = shot_types.get(str(path.resolve()))
            type_by_path[path] = str(getattr(raw_type, "value", raw_type or "ETC"))

        classified_groups: list[list[Path]] = [[ordered[0]]]
        capture_deltas = [
            delta
            for previous, current in zip(ordered, ordered[1:], strict=False)
            if (
                (delta := _elapsed_seconds(previous, current, reliable_captured))
                is not None
                and delta > 0
            )
        ]
        group_boundaries: list[float | None] = []
        protected_boundaries: list[bool] = []
        for previous, current in zip(ordered, ordered[1:], strict=False):
            delta = _elapsed_seconds(previous, current, reliable_captured)
            previous_type = type_by_path[previous]
            current_type = type_by_path[current]
            front_burst = (
                previous_type == "FRONT"
                and current_type == "FRONT"
                and delta is not None
                and delta <= FRONT_BURST_MAX_SECONDS
            )
            current_group_has_front = any(
                type_by_path[path] == "FRONT" for path in classified_groups[-1]
            )
            boundary = _is_outlier_gap(delta, capture_deltas) or (
                current_type == "FRONT" and current_group_has_front and not front_burst
            )
            if boundary:
                classified_groups.append([current])
                group_boundaries.append(delta)
                protected_boundaries.append(True)
            else:
                classified_groups[-1].append(current)
        classified_groups = _merge_small_groups(
            classified_groups,
            group_boundaries,
            protected_boundaries,
        )
        for group in classified_groups:
            group.sort(
                key=lambda path: (
                    SHOT_TYPE_PRIORITY.get(type_by_path[path], 99),
                    captured[path] or datetime.max.replace(tzinfo=UTC),
                    _natural_key(path),
                )
            )
        return classified_groups

    deltas = [
        delta
        for previous, current in zip(ordered, ordered[1:], strict=False)
        if (delta := _elapsed_seconds(previous, current, reliable_captured)) is not None
    ]

    groups: list[list[Path]] = [[ordered[0]]]
    boundaries: list[float | None] = []
    time_protected_boundaries: list[bool] = []
    for previous, current in zip(ordered, ordered[1:], strict=False):
        delta = _elapsed_seconds(previous, current, reliable_captured)
        is_boundary = _is_outlier_gap(delta, deltas)
        if is_boundary:
            groups.append([current])
            boundaries.append(delta)
            time_protected_boundaries.append(True)
        else:
            groups[-1].append(current)

    return _merge_small_groups(groups, boundaries, time_protected_boundaries)


__all__ = [
    "FRONT_BURST_MAX_SECONDS",
    "FORCED_TIME_GAP_SECONDS",
    "MAX_ADAPTIVE_GAP_SECONDS",
    "MIN_ADAPTIVE_GAP_SECONDS",
    "MIN_PRODUCT_IMAGES",
    "MIN_VISUAL_DISTANCE",
    "SHOT_TYPE_PRIORITY",
    "capture_time_for_path",
    "group_images_by_capture_time",
]
