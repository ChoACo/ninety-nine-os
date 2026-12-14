"""Shared widgets and helpers for channel-specific product studios."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Sequence

from PyQt6.QtCore import QSize, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.entities import Sku, SkuMedia
from nnos.domain.enums import MediaRole
from nnos.domain.media_order import effective_media
from nnos.hud.theme import BORDER, ELEVATED, FOREGROUND, MUTED, SUCCESS, SURFACE
from nnos.hud.widgets.design_system import format_progress_text
from nnos.hud.widgets.thumbnails import load_thumbnail_pixmap
from nnos.ledger.sku_repo import SkuRepository
from nnos.orchestrator.session_coordinator import (
    ChannelSessionCoordinator,
    run_with_user_session,
)

ProgressLabel = Callable[[str], None]
StudioOperation = Callable[[ProgressLabel], object]

CHANNEL_CARD_QSS = f"""
QListWidget#channelSkuList {{
    background-color: {SURFACE};
    border: 0;
}}
QListWidget#channelSkuList::item {{
    background: transparent;
    border: 0;
    padding: 0;
}}
QFrame#channelSkuCard {{
    background-color: {SURFACE};
    border: 1px solid {BORDER};
    border-radius: 10px;
}}
QFrame#channelSkuCard[selected="true"] {{
    background-color: {ELEVATED};
    border: 1px solid {SUCCESS};
}}
QLabel#channelSkuThumbnail {{
    background: transparent;
    border: 0;
}}
QLabel#channelSkuTitle {{
    color: {FOREGROUND};
    font-size: 13px;
    font-weight: 600;
}}
QLabel#channelSkuPrice {{
    color: {MUTED};
    font-size: 11px;
}}
QLabel#channelSkuBadge {{
    color: {SUCCESS};
    background-color: {ELEVATED};
    border: 1px solid {BORDER};
    border-radius: 8px;
    padding: 1px 6px;
    font-size: 10px;
}}
"""


class ChannelStudioTask(QThread):
    """Run one channel publish/save command without blocking the HUD thread."""

    progress = pyqtSignal(str)
    progress_detail = pyqtSignal(int, int, str)
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(
        self,
        operation: StudioOperation,
        parent: QWidget,
        *,
        session_coordinator: ChannelSessionCoordinator | None = None,
        channel_scope: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._operation = operation
        self._session_coordinator = session_coordinator
        self._channel_scope = channel_scope

    def emit_progress(self, *args: object) -> None:
        """Accept either (text,) or (current, total, label) progress reports."""
        if len(args) >= 3 and isinstance(args[0], int) and isinstance(args[1], int):
            current, total, message = args[0], args[1], str(args[2])
            self.progress_detail.emit(current, total, message)
            self.progress.emit(format_progress_text(current, total, message))
            return
        text = str(args[0]) if args else "진행 중…"
        self.progress_detail.emit(0, 0, text)
        self.progress.emit(text)

    def run(self) -> None:
        try:
            result = run_with_user_session(
                self._session_coordinator,
                self._channel_scope,
                lambda: self._operation(self.emit_progress),
            )
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.succeeded.emit(result)


class ChannelSkuList(QListWidget):
    """Inventory list that keeps item widgets inside the list viewport."""

    def resizeEvent(self, event: object) -> None:
        super().resizeEvent(event)  # type: ignore[arg-type]
        viewport = self.viewport()
        if viewport is None:
            return
        width = max(0, viewport.width() - 8)
        for row in range(self.count()):
            item = self.item(row)
            if item is not None:
                item.setSizeHint(QSize(width, item.sizeHint().height()))


class ChannelSkuCard(QFrame):
    """Compact thumbnail, title, price, and recommendation badge row."""

    def __init__(
        self,
        sku: Sku,
        thumbnail: QPixmap,
        price_text: str,
        badge_text: str,
        *,
        tooltip: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.sku_id = sku.sku_id
        self.setObjectName("channelSkuCard")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setMinimumWidth(0)
        self.setMinimumHeight(74)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        root = QHBoxLayout(self)
        root.setContentsMargins(6, 6, 9, 6)
        root.setSpacing(8)

        self.thumbnail_label = QLabel()
        self.thumbnail_label.setObjectName("channelSkuThumbnail")
        self.thumbnail_label.setFixedSize(62, 62)
        self.thumbnail_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumbnail_label.setPixmap(thumbnail)
        root.addWidget(self.thumbnail_label)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(4)
        identity = sku.title.strip() or " · ".join(
            part for part in (sku.brand.strip(), sku.size.strip()) if part
        ) or "상품명 미입력"
        self.title_label = QLabel(identity)
        self.title_label.setObjectName("channelSkuTitle")
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.title_label.setToolTip(identity)
        info.addWidget(self.title_label)

        meta = QHBoxLayout()
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(6)
        self.price_label = QLabel(price_text)
        self.price_label.setObjectName("channelSkuPrice")
        meta.addWidget(self.price_label)
        self.badge_label = QLabel(badge_text)
        self.badge_label.setObjectName("channelSkuBadge")
        self.badge_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        if tooltip:
            self.badge_label.setToolTip(tooltip)
            self.title_label.setToolTip(f"{identity}\n{tooltip}")
        meta.addWidget(self.badge_label, 1)
        info.addLayout(meta)
        root.addLayout(info, 1)
        self.set_selected(False)

    def set_selected(self, selected: bool) -> None:
        self.setProperty("selected", selected)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()


def primary_media(media: Sequence[SkuMedia]) -> SkuMedia | None:
    """Return the effective primary photo, preferring authentic cutouts."""
    visible = effective_media(list(media))
    primary = next((item for item in visible if item.is_primary), None)
    if primary is None:
        primary = next(
            (item for item in visible if item.media_role == MediaRole.STUDIO_SHADOW),
            None,
        )
    if primary is None and visible:
        primary = visible[0]
    return primary


def media_thumbnail_path(media: SkuMedia) -> str:
    """Use the generated cutout for studio rows and the original otherwise."""
    if media.media_role in {MediaRole.STUDIO_SHADOW, MediaRole.STUDIO_VTON}:
        return media.studio_path or media.original_path
    return media.original_path


def load_sku_thumbnail(
    repository: SkuRepository,
    sku_id: str,
    *,
    size: int = 62,
    radius: int = 9,
) -> QPixmap:
    """Load one cached square thumbnail for a ledger SKU."""
    media = primary_media(repository.list_media(sku_id))
    if media is None:
        return QPixmap()
    return load_thumbnail_pixmap(
        media_thumbnail_path(media), size=size, radius=radius
    )


def progress_callback(report: Callable[..., None]) -> Callable[..., None]:
    """Adapt a studio progress sink to 3-argument service callbacks with % formatting."""

    def callback(*args: object) -> None:
        if len(args) == 1:
            report(str(args[0]))
            return
        if len(args) >= 3:
            current, total, message = args[0], args[1], str(args[2])
            if isinstance(current, int) and isinstance(total, int):
                try:
                    report(current, total, message)
                    return
                except TypeError:
                    report(format_progress_text(current, total, message))
                    return
            suffix = f" ({current}/{total})" if total else ""
            report(f"{message}{suffix}")
            return
        report(" · ".join(str(arg) for arg in args))

    return callback


def call_with_supported_kwargs(
    command: Callable[..., object],
    *args: object,
    **kwargs: object,
) -> object:
    """Call a runtime command while omitting kwargs its test double cannot accept."""
    try:
        parameters = inspect.signature(command).parameters.values()
    except (TypeError, ValueError):
        return command(*args, **kwargs)
    if any(item.kind == inspect.Parameter.VAR_KEYWORD for item in parameters):
        return command(*args, **kwargs)
    accepted = {
        item.name
        for item in parameters
        if item.kind
        in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }
    return command(*args, **{key: value for key, value in kwargs.items() if key in accepted})


__all__ = [
    "CHANNEL_CARD_QSS",
    "ChannelSkuCard",
    "ChannelSkuList",
    "ChannelStudioTask",
    "call_with_supported_kwargs",
    "load_sku_thumbnail",
    "media_thumbnail_path",
    "primary_media",
    "progress_callback",
]
