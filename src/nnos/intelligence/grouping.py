"""Timestamp and EXIF based photo grouping for studio-folder intake."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image, UnidentifiedImageError

FORCED_TIME_GAP_SECONDS = 180.0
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
    captured = _exif_capture_time(path) or _filename_capture_time(path)
    if captured is not None:
        return captured
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError:
        return None


def _natural_key(path: Path) -> tuple[tuple[int, int | str], ...]:
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"(\d+)", path.name)
        if part
    )


def group_images_by_capture_time(
    paths: Iterable[str | Path],
) -> list[list[Path]]:
    """Sort captures chronologically and split at 180s+ capture-time gaps.

    EXIF ``DateTimeOriginal`` takes precedence over filename timestamps, followed
    by file modification time when neither capture timestamp is available.
    """
    candidates = [Path(path) for path in paths]
    if not candidates:
        return []
    captured = {path: _capture_time(path) for path in candidates}
    ordered = sorted(
        candidates,
        key=lambda path: (
            0 if captured[path] is not None else 1,
            captured[path] or datetime.max.replace(tzinfo=UTC),
            _natural_key(path),
            str(path.resolve()).casefold(),
        ),
    )
    groups: list[list[Path]] = [[ordered[0]]]
    for path in ordered[1:]:
        previous = groups[-1][-1]
        previous_time = captured[previous]
        current_time = captured[path]
        if (
            previous_time is not None
            and current_time is not None
            and max(0.0, (current_time - previous_time).total_seconds())
            >= FORCED_TIME_GAP_SECONDS
        ):
            groups.append([])
        groups[-1].append(path)
    return groups


__all__ = ["FORCED_TIME_GAP_SECONDS", "group_images_by_capture_time"]
