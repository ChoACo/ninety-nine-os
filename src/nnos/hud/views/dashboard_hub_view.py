"""OS-core dashboard and exception queue hub."""

from __future__ import annotations

from PyQt6.QtWidgets import QTabWidget, QWidget

from nnos.hud.views.dashboard_view import DashboardView
from nnos.hud.views.exception_queue import ExceptionQueueView


class DashboardHubView(QTabWidget):
    """Group operating overview and exception approval in the OS-core hub."""

    def __init__(
        self,
        dashboard: DashboardView,
        exceptions: ExceptionQueueView,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.dashboard = dashboard
        self.exceptions = exceptions
        self.addTab(dashboard, "📊 운영 개요")
        self.addTab(exceptions, "⚠ 예외 승인함 (0)")

    def set_exception_count(self, count: int) -> None:
        """Refresh the exception count shown in the tab title."""
        safe_count = max(0, count)
        self.setTabText(1, f"⚠ 예외 승인함 ({safe_count})")

    def open_exceptions_tab(self) -> None:
        """Select the exception queue tab."""
        self.setCurrentIndex(1)


__all__ = ["DashboardHubView"]
