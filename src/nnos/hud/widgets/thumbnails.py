"""Cached, EXIF-corrected, rounded thumbnails for the review HUD."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps
from PyQt6.QtGui import QImage, QPixmap


def _pil_to_pixmap(image: Image.Image) -> QPixmap:
    rgba = image.convert("RGBA")
    data = rgba.tobytes("raw", "RGBA")
    qimage = QImage(
        data,
        rgba.width,
        rgba.height,
        rgba.width * 4,
        QImage.Format.Format_RGBA8888,
    ).copy()
    return QPixmap.fromImage(qimage)


@lru_cache(maxsize=512)
def _load_thumbnail(
    path: str,
    mtime_ns: int,
    size: int,
    radius: int,
) -> QPixmap:
    del mtime_ns  # cache key only; changing mtime invalidates the entry
    try:
        with Image.open(path) as opened:
            oriented = ImageOps.exif_transpose(opened)
            cropped = ImageOps.fit(
                oriented.convert("RGB"),
                (size, size),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            thumbnail = cropped.convert("RGBA")
            if radius > 0:
                mask = Image.new("L", thumbnail.size, 0)
                ImageDraw.Draw(mask).rounded_rectangle(
                    (0, 0, thumbnail.width - 1, thumbnail.height - 1),
                    radius=radius,
                    fill=255,
                )
                thumbnail.putalpha(mask)
            return _pil_to_pixmap(thumbnail)
    except (OSError, ValueError, Image.DecompressionBombError):
        return QPixmap()


def load_thumbnail_pixmap(
    path: str | Path,
    *,
    size: int,
    radius: int = 0,
) -> QPixmap:
    """Load a square, centre-cropped thumbnail honoring EXIF orientation.

    The decoded pixmap is cached by absolute path, mtime, size, and corner
    radius so scrolling the filmstrip or switching SKUs stays responsive.
    """
    resolved = Path(path)
    try:
        stat = resolved.stat()
    except OSError:
        return QPixmap()
    try:
        absolute = str(resolved.resolve(strict=False))
    except OSError:
        absolute = str(resolved)
    return _load_thumbnail(absolute, stat.st_mtime_ns, size, radius)
