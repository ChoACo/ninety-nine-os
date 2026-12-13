"""Independent Bunjang sales-channel workspace."""

from __future__ import annotations

from PyQt6.QtWidgets import QSizePolicy, QTabWidget, QVBoxLayout, QWidget


class BunjangWorkspaceView(QTabWidget):
    """Compose existing Bunjang inventory, optimization, and liquidation views."""

    def __init__(
        self,
        operations_panel: QWidget | None,
        inventory_panel: QWidget,
        optimization_view: QWidget,
        cashflow_view: QWidget,
        parent: QWidget | None = None,
        *,
        studio_view: QWidget | None = None,
        queue_view: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.studio_view = studio_view
        self.queue_view = queue_view
        if studio_view is not None:
            self.addTab(studio_view, "🎨 번장 작업실")
        if queue_view is not None:
            self.addTab(queue_view, "⏳ 번장 등록 대기열")
        listing_page = QWidget()
        layout = QVBoxLayout(listing_page)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        if operations_panel is not None:
            operations_panel.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
            )
            layout.addWidget(operations_panel)
        layout.addWidget(inventory_panel, 1)
        inventory_panel.setVisible(True)

        self.addTab(listing_page, "⚡ 번장 상품 · 동기화")
        self.addTab(optimization_view, "📈 가격 · 노출 최적화")
        self.addTab(cashflow_view, "🔥 번장 급매 · 복구")


__all__ = ["BunjangWorkspaceView"]
