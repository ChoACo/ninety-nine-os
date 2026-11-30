"""Aspect-preserving image display that always renders from its original pixmap."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QColor, QImageReader, QPainter, QPixmap
from PyQt6.QtWidgets import QSizePolicy, QWidget


def load_image_pixmap(path: str | Path) -> QPixmap:
    """Load an image while honoring EXIF orientation metadata."""
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    image = reader.read()
    return QPixmap.fromImage(image) if not image.isNull() else QPixmap()


class AspectImageCanvas(QWidget):
    """Paint an original pixmap into a bounded, aspect-preserving canvas."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._source = QPixmap()
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.setMinimumSize(160, 120)
        self.setAutoFillBackground(False)

    @property
    def source_pixmap(self) -> QPixmap:
        """Return a copy of the unscaled source image."""
        return QPixmap(self._source)

    def set_pixmap(self, pixmap: QPixmap | None) -> None:
        """Replace the source image without scaling or mutating it."""
        self._source = QPixmap(pixmap) if pixmap is not None else QPixmap()
        self.update()

    def load_path(self, path: str | Path) -> None:
        """Load a source image with EXIF auto-rotation enabled."""
        self.set_pixmap(load_image_pixmap(path))

    def clear(self) -> None:
        """Clear the current image."""
        self._source = QPixmap()
        self.update()

    def sizeHint(self) -> QSize:
        if self._source.isNull():
            return QSize(640, 640)
        return self._source.size().scaled(
            QSize(640, 640), Qt.AspectRatioMode.KeepAspectRatio
        )

    def paintEvent(self, event: object) -> None:
        del event
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#18181b"))
        if self._source.isNull():
            painter.setPen(QColor("#8b8b92"))
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "사진을 선택하세요",
            )
            return

        target = self._source.size().scaled(
            self.size(), Qt.AspectRatioMode.KeepAspectRatio
        )
        target_rect = self.rect()
        x = (target_rect.width() - target.width()) // 2
        y = (target_rect.height() - target.height()) // 2
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawPixmap(x, y, target.width(), target.height(), self._source)
