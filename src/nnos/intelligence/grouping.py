"""Timestamp and verified shot-type based photo grouping for folder intake."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from PIL import Image, UnidentifiedImageError

from nnos.domain.media_order import SHOT_TYPE_PRIORITY

FORCED_TIME_GAP_SECONDS = 180.0
FRONT_BURST_MAX_SECONDS = 5.0
FRONT_BURST_SIMILARITY_MAX_SECONDS = 15.0
MIN_PRODUCT_IMAGES = 3
MIN_VISUAL_DISTANCE = 0.09
HANGER_SWAP_GAP_SECONDS = 50.0
FALLBACK_TIME_GAP_SECONDS = 45.0
OVERMERGE_CHECK_MIN_PHOTOS = 8
OVERMERGE_GAP_SECONDS = 30.0
OVERMERGE_VISUAL_DISTANCE = 0.14
DERIVED_IMAGE_SUFFIXES = ("_studio.jpg", "_studio.png", "_clean.jpg", "_clean.png")
IGNORED_FOLDER_NAMES = frozenset({"원본사진", "확인요망", ".ninety-nine-studio"})
_FILENAME_TIMESTAMP = re.compile(
    r"(?<!\d)(?P<date>\d{8})_(?P<time>\d{6})(?P<fraction>_?\d+)?(?!\d)"
)
_TAG_TYPES = frozenset({"TAG", "CARE_LABEL"})
_BODY_TYPES = frozenset({"FRONT", "BACK", "UPPER", "DETAIL"})
_LOCKED_BOUNDARIES = frozenset(
    {
        "time_gap_split",
        "learned_boundary",
        "hanger_gap_split",
        "visual_gap_split",
    }
)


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
    fraction = (match.group("fraction") or "").lstrip("_")
    if fraction:
        parsed = parsed.replace(
            microsecond=int(fraction[:3].ljust(3, "0")) * 1000
        )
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


def _reliable_capture_time(path: Path) -> datetime | None:
    """Return camera capture metadata, excluding filesystem modification time."""
    return _filename_capture_time(path) or _exif_capture_time(path)


def _capture_time(path: Path) -> datetime | None:
    """Return filename capture time, falling back only to EXIF metadata."""
    return _reliable_capture_time(path)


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


def _numeric_image_groups(paths: Sequence[Path]) -> list[list[Path]] | None:
    """Retain camera-app numbered-folder SKU starts (``1.jpg``, ``2.jpg``...)."""
    if not paths or any(not path.stem.isdigit() for path in paths):
        return None
    groups: list[list[Path]] = []
    for path in sorted(paths, key=lambda item: (int(item.stem), _natural_key(item))):
        if int(path.stem) == 1 and groups:
            groups.append([path])
        elif groups:
            groups[-1].append(path)
        else:
            groups.append([path])
    return groups


def discover_images(folder: str | Path) -> list[Path]:
    """Recursively discover source photos, excluding generated and exception files."""
    root = Path(folder).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Not a directory: {root}")
    ignored_names = {item.casefold() for item in IGNORED_FOLDER_NAMES}
    if root.name.casefold() in ignored_names:
        return []
    extensions = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".heic"}
    paths = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.casefold() not in extensions:
            continue
        if any(path.name.casefold().endswith(suffix) for suffix in DERIVED_IMAGE_SUFFIXES):
            continue
        try:
            directories = path.resolve().relative_to(root).parts[:-1]
        except ValueError:
            continue
        if any(name.casefold() in ignored_names for name in directories):
            continue
        paths.append(path)
    return paths


def _visual_signature(path: Path) -> tuple[tuple[float, ...], ...] | None:
    """Build a small color/layout signature for cautious FRONT burst matching."""
    try:
        with Image.open(path) as image:
            thumbnail = image.convert("RGB")
            thumbnail.thumbnail((32, 32), Image.Resampling.BILINEAR)
            canvas = Image.new("RGB", (32, 32), (0, 0, 0))
            canvas.paste(
                thumbnail,
                ((32 - thumbnail.width) // 2, (32 - thumbnail.height) // 2),
            )
        pixels = cast(
            list[tuple[int, int, int]],
            list(canvas.resize((16, 16), Image.Resampling.BILINEAR).get_flattened_data()),
        )
        histograms: list[list[int]] = [[0] * 8 for _ in range(3)]
        for pixel in pixels:
            for channel, value in enumerate(pixel):
                histograms[channel][min(value // 32, 7)] += 1
        count = float(len(pixels))
        histogram = tuple(value / count for channel in histograms for value in channel)
        layout_image = canvas.convert("L").resize((8, 8), Image.Resampling.BILINEAR)
        layout_pixels = cast(list[int], list(layout_image.get_flattened_data()))
        layout = tuple(value / 255.0 for value in layout_pixels)
        return histogram, layout
    except (OSError, UnidentifiedImageError):
        return None


def _visual_distance(
    first: tuple[tuple[float, ...], ...] | None,
    second: tuple[tuple[float, ...], ...] | None,
) -> float | None:
    if first is None or second is None:
        return None
    histogram_distance = sum(
        abs(left - right) for left, right in zip(first[0], second[0], strict=True)
    ) / 6.0
    layout_distance = sum(
        abs(left - right) for left, right in zip(first[1], second[1], strict=True)
    ) / len(first[1])
    return 0.4 * histogram_distance + 0.6 * layout_distance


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


def _normalize_shot_type(value: object) -> str:
    return str(getattr(value, "value", value or "ETC")).upper()


def sort_images_chronologically(
    paths: Iterable[str | Path],
    captured_times: Mapping[Path, datetime] | None = None,
) -> list[Path]:
    """Sort camera filenames naturally, or vault hash names by capture time.

    Camera filenames encode the shooting sequence, so they keep natural order.
    Vault copies are named ``<sha256>_1200.jpg`` and carry no timestamp; when
    any such path is present and ``captured_times`` has values, capture time is
    the primary key and natural path order breaks ties or fills gaps.
    """
    candidates = [Path(path) for path in paths]
    if captured_times and any(
        _filename_capture_time(path) is None for path in candidates
    ):
        def capture_key(path: Path) -> tuple[object, ...]:
            captured = captured_times.get(path)
            natural = (_natural_key(path), str(path).casefold())
            if captured is None:
                return (1, 0.0, *natural)
            return (0, captured.timestamp(), *natural)

        return sorted(candidates, key=capture_key)
    return sorted(
        candidates,
        key=lambda path: (_natural_key(path), str(path).casefold()),
    )


def _boundary_source(
    previous_type: str,
    current_type: str,
    delta: float | None,
    previous_path: Path,
    current_path: Path,
    current_group: Sequence[Path],
    type_by_path: Mapping[Path, str],
    signatures: dict[Path, tuple[tuple[float, ...], ...] | None],
) -> str | None:
    if delta is not None and delta >= FORCED_TIME_GAP_SECONDS:
        return "time_gap_split"
    if previous_type in _TAG_TYPES and current_type not in _TAG_TYPES:
        if current_type in _BODY_TYPES:
            return "ai_tag_to_front" if current_type == "FRONT" else "ai_tag_to_body"
    if (
        len(current_group) >= MIN_PRODUCT_IMAGES
        and current_type not in _TAG_TYPES
        and delta is not None
    ):
        fallback_gap = previous_type == "ETC" and current_type == "ETC"
        threshold = (
            FALLBACK_TIME_GAP_SECONDS if fallback_gap else HANGER_SWAP_GAP_SECONDS
        )
        if delta >= threshold:
            return "hanger_gap_split"
    if (
        len(current_group) >= OVERMERGE_CHECK_MIN_PHOTOS
        and current_type not in _TAG_TYPES
        and delta is not None
        and delta >= OVERMERGE_GAP_SECONDS
    ):
        if previous_path not in signatures:
            signatures[previous_path] = _visual_signature(previous_path)
        if current_path not in signatures:
            signatures[current_path] = _visual_signature(current_path)
        distance = _visual_distance(signatures[previous_path], signatures[current_path])
        if distance is not None and distance >= OVERMERGE_VISUAL_DISTANCE:
            return "visual_gap_split"
    if current_type != "FRONT" or not any(type_by_path[path] == "FRONT" for path in current_group):
        return None
    if delta is not None and delta <= FRONT_BURST_MAX_SECONDS:
        return None
    has_body_or_tag = any(
        type_by_path[path] in {"BACK", "TAG", "CARE_LABEL"} for path in current_group
    )
    if not has_body_or_tag and delta is not None and delta <= FRONT_BURST_SIMILARITY_MAX_SECONDS:
        if previous_path not in signatures:
            signatures[previous_path] = _visual_signature(previous_path)
        if current_path not in signatures:
            signatures[current_path] = _visual_signature(current_path)
        distance = _visual_distance(signatures[previous_path], signatures[current_path])
        if distance is not None and distance <= MIN_VISUAL_DISTANCE:
            return None
    has_tag = any(type_by_path[path] in _TAG_TYPES for path in current_group)
    if not has_tag and delta is not None and delta < HANGER_SWAP_GAP_SECONDS:
        first_front = next(
            (path for path in current_group if type_by_path[path] == "FRONT"),
            None,
        )
        if first_front is not None:
            if first_front not in signatures:
                signatures[first_front] = _visual_signature(first_front)
            if current_path not in signatures:
                signatures[current_path] = _visual_signature(current_path)
            distance = _visual_distance(
                signatures[first_front], signatures[current_path]
            )
            if distance is not None and distance <= OVERMERGE_VISUAL_DISTANCE:
                return None
    return "ai_front_start"


def _balance_small_groups(
    ordered: Sequence[Path],
    type_by_path: Mapping[Path, str],
    cuts: set[int],
    sources: dict[int, str],
    captured_times: Mapping[Path, datetime] | None,
) -> tuple[set[int], dict[int, str]]:
    """Score adjacent boundaries and absorb only unprotected 1-2-photo fragments."""

    def groups() -> list[tuple[int, int]]:
        starts = [0, *(cut + 1 for cut in sorted(cuts))]
        ends = [*sorted(cuts), len(ordered) - 1]
        return list(zip(starts, ends, strict=True)) if ordered else []

    while True:
        current_groups = groups()
        if len(current_groups) < 2:
            break
        merged = False
        for fragment_index, (start, end) in enumerate(current_groups):
            if end - start + 1 >= MIN_PRODUCT_IMAGES:
                continue
            fragment_types = {
                type_by_path[ordered[index]] for index in range(start, end + 1)
            }
            if fragment_index > 0 and fragment_types <= _TAG_TYPES:
                boundary = start - 1
                # Tags/labels belong to the preceding garment even when that
                # garment was closed by a hanger-swap or overmerge boundary.
                if sources.get(boundary) != "time_gap_split":
                    cuts.discard(boundary)
                    sources.pop(boundary, None)
                    merged = True
                    break
            candidates: list[tuple[float, int]] = []
            if fragment_index > 0:
                boundary = start - 1
                if sources.get(boundary) not in _LOCKED_BOUNDARIES:
                    delta = _elapsed_seconds(ordered[boundary], ordered[start], captured_times)
                    score = 60.0 if delta is None else delta
                    if fragment_types <= _TAG_TYPES:
                        score -= 100.0
                    is_tag_to_front = (
                        type_by_path[ordered[boundary]] in _TAG_TYPES
                        and type_by_path[ordered[start]] == "FRONT"
                    )
                    if is_tag_to_front:
                        score += 100.0
                    if score < 100.0 and not is_tag_to_front:
                        candidates.append((score, boundary))
            if fragment_index < len(current_groups) - 1:
                boundary = end
                if sources.get(boundary) not in _LOCKED_BOUNDARIES:
                    delta = _elapsed_seconds(ordered[end], ordered[end + 1], captured_times)
                    score = 60.0 if delta is None else delta
                    if type_by_path[ordered[start]] == "FRONT":
                        score -= 10.0
                    is_tag_to_front = (
                        type_by_path[ordered[end]] in _TAG_TYPES
                        and type_by_path[ordered[end + 1]] == "FRONT"
                    )
                    if is_tag_to_front:
                        score += 100.0
                    if score < 100.0 and not is_tag_to_front:
                        candidates.append((score, boundary))
            if not candidates:
                continue
            _, removed_boundary = min(candidates, key=lambda item: item[0])
            cuts.discard(removed_boundary)
            sources.pop(removed_boundary, None)
            merged = True
            break
        if not merged:
            break
    return cuts, sources


def group_images_by_capture_time(
    paths: Iterable[str | Path],
    *,
    shot_types: Mapping[str, object] | None = None,
    captured_times: Mapping[Path, datetime] | None = None,
    learned_decisions: Mapping[int, bool] | None = None,
) -> list[list[Path]]:
    """Group images by strict filename order, verified shot types, and learned cuts.

    Sorting is always natural filename/path order; filename timestamps are used
    only to measure elapsed time. Only a reliable 180-second gap creates a forced
    time boundary; short intervals are interpreted through the shot sequence, not
    as product boundaries.
    """
    candidates = [Path(path) for path in paths]
    if not candidates:
        return []
    if shot_types is None and not learned_decisions and captured_times is None:
        numeric_groups = _numeric_image_groups(candidates)
        if numeric_groups is not None:
            return numeric_groups
    reliable: dict[Path, datetime] = {}
    for path in candidates:
        value = (
            captured_times.get(path) if captured_times is not None else None
        ) or _reliable_capture_time(path)
        if value is not None:
            reliable[path] = value
    ordered = sort_images_chronologically(candidates, captured_times)
    type_by_path: dict[Path, str] = {}
    for path in ordered:
        raw_type = None if shot_types is None else shot_types.get(str(path))
        if raw_type is None and shot_types is not None:
            raw_type = shot_types.get(str(path.resolve()))
        type_by_path[path] = _normalize_shot_type(raw_type)
    signatures: dict[Path, tuple[tuple[float, ...], ...] | None] = {}

    cuts: set[int] = set()
    sources: dict[int, str] = {}
    learned = learned_decisions or {}
    for index in range(1, len(ordered)):
        boundary_index = index - 1
        if boundary_index in learned:
            if learned[boundary_index]:
                cuts.add(boundary_index)
                sources[boundary_index] = "learned_boundary"
            else:
                sources[boundary_index] = "learned_merge"
            continue
        previous, current = ordered[index - 1], ordered[index]
        source = _boundary_source(
            type_by_path[previous],
            type_by_path[current],
            _elapsed_seconds(previous, current, reliable),
            previous,
            current,
            ordered[max(0, (max(cuts) + 1 if cuts else 0)) : index],
            type_by_path,
            signatures,
        )
        if source is not None:
            cuts.add(boundary_index)
            sources[boundary_index] = source

    cuts, _ = _balance_small_groups(ordered, type_by_path, cuts, sources, reliable)
    starts = [0, *(index + 1 for index in sorted(cuts))]
    ends = [*sorted(cuts), len(ordered) - 1]
    result: list[list[Path]] = []
    for start, end in zip(starts, ends, strict=True):
        group = list(ordered[start : end + 1])
        front = next((path for path in group if type_by_path[path] == "FRONT"), None)
        if front is not None and group.index(front) <= 1:
            group = [front, *(path for path in group if path != front)]
        result.append(group)
    return result


__all__ = [
    "DERIVED_IMAGE_SUFFIXES",
    "FALLBACK_TIME_GAP_SECONDS",
    "FORCED_TIME_GAP_SECONDS",
    "FRONT_BURST_MAX_SECONDS",
    "HANGER_SWAP_GAP_SECONDS",
    "IGNORED_FOLDER_NAMES",
    "MIN_PRODUCT_IMAGES",
    "MIN_VISUAL_DISTANCE",
    "OVERMERGE_CHECK_MIN_PHOTOS",
    "OVERMERGE_GAP_SECONDS",
    "OVERMERGE_VISUAL_DISTANCE",
    "SHOT_TYPE_PRIORITY",
    "capture_time_for_path",
    "discover_images",
    "group_images_by_capture_time",
    "sort_images_chronologically",
]
