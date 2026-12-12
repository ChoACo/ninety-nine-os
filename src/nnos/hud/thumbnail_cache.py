"""Safe, bounded cache for local SKU thumbnail icons."""

from __future__ import annotations

import re
from collections import OrderedDict
from pathlib import Path

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QColor, QIcon, QImage, QImageReader, QPainter, QPixmap


class ThumbnailIconCache:
    """Decode local images into small icons and retain them in an LRU cache."""

    def __init__(self, max_entries: int = 512) -> None:
        self.max_entries = max(1, int(max_entries))
        self._cache: OrderedDict[tuple[str, int, int, int], QPixmap] = OrderedDict()

    def pixmap(
        self,
        path: str | Path | None,
        size: QSize | None = None,
    ) -> QPixmap:
        """Return a safely decoded local thumbnail or a neutral placeholder."""
        size = size or QSize(52, 52)
        target = QSize(max(1, size.width()), max(1, size.height()))
        cache_key = self._cache_key(path, target)
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache.move_to_end(cache_key)
            return QPixmap(cached)

        image = self._read_image(path, target)
        pixmap = QPixmap.fromImage(image) if not image.isNull() else self._placeholder(target)
        self._cache[cache_key] = pixmap
        self._cache.move_to_end(cache_key)
        while len(self._cache) > self.max_entries:
            self._cache.popitem(last=False)
        return QPixmap(pixmap)

    def icon(
        self,
        path: str | Path | None,
        size: QSize | None = None,
    ) -> QIcon:
        """Return an icon backed by the cached thumbnail or placeholder."""
        return QIcon(self.pixmap(path, size))

    def clear(self) -> None:
        """Drop cached pixmaps, for example after an image editing session."""
        self._cache.clear()

    @staticmethod
    def _cache_key(
        path: str | Path | None, size: QSize
    ) -> tuple[str, int, int, int]:
        try:
            local_path = ThumbnailIconCache._local_path(path)
            if local_path is None:
                return "", size.width(), size.height(), 0
            resolved = local_path.resolve(strict=False)
            stat = resolved.stat()
            signature = stat.st_mtime_ns ^ stat.st_size
            return str(resolved), size.width(), size.height(), signature
        except (OSError, RuntimeError, TypeError, ValueError):
            return str(path or ""), size.width(), size.height(), 0

    @staticmethod
    def _read_image(path: str | Path | None, size: QSize) -> QImage:
        try:
            local_path = ThumbnailIconCache._local_path(path)
            if local_path is None:
                return QImage()
            if not local_path.is_file():
                return QImage()
            reader = QImageReader(str(local_path))
            reader.setAutoTransform(True)
            source_size = reader.size()
            if source_size.isValid():
                reader.setScaledSize(
                    source_size.scaled(size, Qt.AspectRatioMode.KeepAspectRatio)
                )
            return reader.read()
        except (OSError, RuntimeError, TypeError, ValueError):
            return QImage()

    @staticmethod
    def _local_path(path: str | Path | None) -> Path | None:
        raw_path = str(path or "").strip()
        if not raw_path or raw_path.startswith(("\\\\", "//")):
            return None
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", raw_path):
            return None
        return Path(raw_path).expanduser()

    @staticmethod
    def _placeholder(size: QSize) -> QPixmap:
        pixmap = QPixmap(size)
        pixmap.fill(QColor("#343A40"))
        painter = QPainter(pixmap)
        painter.setPen(QColor("#69727C"))
        margin = min(5, max(0, min(size.width(), size.height()) // 5))
        painter.drawRect(margin, margin, size.width() - margin * 2, size.height() - margin * 2)
        painter.end()
        return pixmap


_thumbnail_icon_cache = ThumbnailIconCache()


def thumbnail_icon_cache() -> ThumbnailIconCache:
    """Return the shared cache used across HUD views."""
    return _thumbnail_icon_cache


__all__ = ["ThumbnailIconCache", "thumbnail_icon_cache"]
