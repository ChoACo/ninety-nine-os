"""Animated accordion navigation group for the mission-control sidebar."""

from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import QEasingCurve, QPropertyAnimation, pyqtSignal
from PyQt6.QtWidgets import (
    QLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)


class AccordionNavGroup(QWidget):
    """One main navigation button and its optional animated subcategory list."""

    headerClicked = pyqtSignal(object, bool)
    expansionRequested = pyqtSignal(object)

    def __init__(
        self,
        title: str,
        parent: QWidget | None = None,
        *,
        expandable: bool = False,
    ) -> None:
        super().__init__(parent)
        self._title = str(title)
        self._expandable = bool(expandable)
        self._expanded = False
        self._sub_buttons: list[QPushButton] = []
        self._sub_callbacks: list[Callable[[], object]] = []

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        self.header_button = QPushButton(self)
        self.header_button.setObjectName("accordionHeaderButton")
        self.header_button.setProperty("accordionHeader", True)
        self.header_button.setProperty("navActive", False)
        self.header_button.setProperty("variant", "subtle")
        self.header_button.setFixedHeight(42)
        self.header_button.clicked.connect(self._on_header_clicked)
        layout.addWidget(self.header_button)

        self.sub_container = QWidget(self)
        self.sub_container.setObjectName("accordionSubContainer")
        self.sub_container.setMinimumHeight(0)
        self.sub_container.setMaximumHeight(0)
        self.sub_container.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        sub_layout = QVBoxLayout(self.sub_container)
        sub_layout.setContentsMargins(12, 2, 2, 4)
        sub_layout.setSpacing(3)
        sub_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        layout.addWidget(self.sub_container)

        self.animation = QPropertyAnimation(
            self.sub_container, b"maximumHeight", self
        )
        self.animation.setDuration(180)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.finished.connect(self._on_animation_finished)
        self.setStyleSheet(
            "QPushButton[accordionHeader='true'] {"
            " text-align: left; padding: 0 8px; border-radius: 5px;"
            "}"
            "QPushButton[subNavButton='true'] {"
            " text-align: left; padding: 0 8px 0 12px; border: none;"
            " border-left: 2px solid transparent; border-radius: 0 5px 5px 0;"
            " color: #A8AFBC; background: transparent;"
            "}"
            "QPushButton[subNavButton='true']:hover {"
            " color: #F4F5F7; background: #1A1E26;"
            "}"
            "QPushButton[subNavActive='true'] {"
            " color: #F4F5F7; background: #202630;"
            " border-left: 2px solid #60A5FA; font-weight: 700;"
            "}"
        )
        self._refresh_header()

    @property
    def sub_buttons(self) -> tuple[QPushButton, ...]:
        """Return the subcategory controls in display order."""
        return tuple(self._sub_buttons)

    @property
    def is_expanded(self) -> bool:
        return self._expanded

    @property
    def has_subcategories(self) -> bool:
        return bool(self._sub_buttons)

    def set_header_label(self, title: str) -> None:
        """Update the visible title without losing the expansion indicator."""
        self._title = str(title)
        self._refresh_header()

    def set_subcategory_label(self, index: int, title: str) -> None:
        button = self._sub_buttons[index]
        button.setText(str(title))

    def add_subcategory(
        self, title: str, callback: Callable[[], object]
    ) -> QPushButton:
        """Append an indented clickable subcategory."""
        if not self._expandable:
            self._expandable = True
            self._refresh_header()
        index = len(self._sub_buttons)
        button = QPushButton(str(title), self.sub_container)
        button.setObjectName("accordionSubButton")
        button.setProperty("subNavButton", True)
        button.setProperty("subNavActive", False)
        button.setProperty("variant", "subtle")
        button.setFixedHeight(34)
        button.clicked.connect(
            lambda _checked=False, sub_index=index: self._on_subcategory_clicked(
                sub_index
            )
        )
        self.sub_container.layout().addWidget(button)
        self._sub_buttons.append(button)
        self._sub_callbacks.append(callback)
        self._refresh_header()
        return button

    def set_active(self, active: bool) -> None:
        self.header_button.setProperty("navActive", bool(active))
        self._refresh_style(self.header_button)

    def set_active_subcategory(self, index: int | None) -> None:
        for button_index, button in enumerate(self._sub_buttons):
            button.setProperty("subNavActive", button_index == index)
            self._refresh_style(button)

    def set_expanded(self, expanded: bool, *, animate: bool = True) -> None:
        """Expand/collapse the subcategory list, optionally with animation."""
        expanded = bool(expanded and self.has_subcategories)
        if expanded == self._expanded:
            return
        was_expanded = self._expanded
        self._expanded = expanded
        self._refresh_header()

        self.animation.stop()
        current_height = self.sub_container.maximumHeight()
        if expanded:
            self.sub_container.setVisible(True)
            self.sub_container.setMaximumHeight(current_height)
            target_height = max(1, self.sub_container.layout().sizeHint().height())
        else:
            target_height = 0

        if animate:
            self.animation.setStartValue(current_height)
            self.animation.setEndValue(target_height)
            self.animation.start()
        else:
            self.sub_container.setMaximumHeight(target_height)
            self.sub_container.setVisible(expanded)

        if expanded and not was_expanded:
            self.expansionRequested.emit(self)

    def _on_header_clicked(self) -> None:
        if self.has_subcategories:
            self.set_expanded(not self._expanded)
        self.headerClicked.emit(self, self._expanded)

    def _on_subcategory_clicked(self, index: int) -> None:
        self.set_active_subcategory(index)
        self._sub_callbacks[index]()

    def _on_animation_finished(self) -> None:
        self.sub_container.setVisible(self._expanded)

    def _refresh_header(self) -> None:
        indicator = " ▾" if self._expanded else " ▸"
        self.header_button.setText(
            f"{self._title}{indicator}"
            if self.has_subcategories or self._expandable
            else self._title
        )

    @staticmethod
    def _refresh_style(button: QPushButton) -> None:
        style = button.style()
        if style is not None:
            style.unpolish(button)
            style.polish(button)
            button.update()


__all__ = ["AccordionNavGroup"]
