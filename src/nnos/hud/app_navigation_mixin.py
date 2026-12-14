"""Navigation bar, sidebar, and tab routing mixin for MissionControlWindow (PR-79)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.theme import (
    MUTED,
    HealthSignal,
)
from nnos.hud.widgets.accordion_sidebar import AccordionNavGroup
from nnos.hud.widgets.integrated_product_dialog import IntegratedProductDialog

CatchupCommand = Callable[[], object]
IntakeCommand = Callable[[dict[str, Any]], object]
ProgressReporter = Callable[[int, int, str], None]
logger = logging.getLogger(__name__)




class MissionControlNavigationMixin:
    """Builds master bar/sidebar and manages workspace tab routing."""

    def _build_master_bar(self) -> QWidget:
        bar = QFrame()
        bar.setFixedHeight(44)
        bar.setStyleSheet("background: #15171C; border-bottom: 1px solid #262A34;")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(14, 2, 12, 2)
        layout.setSpacing(7)

        brand = QLabel("99 OS")
        brand.setStyleSheet("font-size: 15px; font-weight: 800; color: #10B981;")
        layout.addWidget(brand)
        layout.addSpacing(6)

        self.budget_labels: dict[str, QLabel] = {}
        self.budget_bars: dict[str, QProgressBar] = {}
        for bucket, title in (("intake", "IN"), ("ops", "OPS")):
            label = QLabel(f"{title} $0/$5")
            label.setMinimumWidth(68)
            label.setStyleSheet("font-size: 10px; color: #9CA3AF;")
            gauge = QProgressBar()
            gauge.setRange(0, 100)
            gauge.setValue(0)
            gauge.setTextVisible(False)
            gauge.setFixedWidth(58)
            gauge.setFixedHeight(6)
            self.budget_labels[bucket] = label
            self.budget_bars[bucket] = gauge
            layout.addWidget(label)
            layout.addWidget(gauge)
        layout.addSpacing(8)
        self.gpu_label = QLabel("RTX 5060 Ti · GPU 0% · 0/16,384 MB")
        self.gpu_label.setStyleSheet("font-size: 11px;")
        layout.addWidget(self.gpu_label)
        self.game_yield_label = QLabel("🎮 게임 양보중")
        self.game_yield_label.setStyleSheet("color: #F59E0B; font-size: 11px; font-weight: 700;")
        self.game_yield_label.setVisible(False)
        layout.addWidget(self.game_yield_label)
        layout.addSpacing(5)
        self.channel_status_label = QLabel("CH")
        self.channel_status_label.setStyleSheet("font-size: 11px; color: #9CA3AF;")
        layout.addWidget(self.channel_status_label)
        self.health_signals: list[HealthSignal] = []
        for _ in range(2):
            signal = HealthSignal(MUTED)
            self.health_signals.append(signal)
            layout.addWidget(signal)
        layout.addStretch(1)
        self.force_stop_button = QPushButton("⏹ 작업 중지")
        self.force_stop_button.setFixedHeight(30)
        self.force_stop_button.setToolTip("현재 실행 중인 모든 백그라운드 작업을 강제 중지합니다.")
        self.force_stop_button.setStyleSheet(
            "QPushButton {"
            " background: #7F1D1D; color: #FEE2E2; border: 1px solid #DC2626;"
            " border-radius: 6px; padding: 0 12px; font-weight: 700; font-size: 12px;"
            "}"
            "QPushButton:hover { background: #B91C1C; }"
            "QPushButton:disabled {"
            " background: #1F2430; color: #6B7280; border: 1px solid #2D3342;"
            "}"
        )
        self.force_stop_button.setEnabled(False)
        self.force_stop_button.clicked.connect(self._force_stop_active_tasks)
        layout.addWidget(self.force_stop_button)
        self.mini_hud_toggle = QPushButton("📌 미니 HUD")
        self.mini_hud_toggle.setFixedHeight(30)
        self.mini_hud_toggle.setProperty("variant", "subtle")
        layout.addWidget(self.mini_hud_toggle)
        return bar

    def _build_sidebar(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setFixedWidth(224)
        sidebar.setStyleSheet("background: #111318; border-right: 1px solid #262A34;")
        self.sidebar_layout = QVBoxLayout(sidebar)
        self.sidebar_layout.setContentsMargins(8, 14, 8, 12)
        self.sidebar_layout.setSpacing(5)
        self.nav_buttons: list[QPushButton] = []
        self.nav_stack_indices = (0, 2, 3, 4, 5)
        self.nav_groups: list[AccordionNavGroup] = []
        band_subcategories = (
            ("밴드 작업실", 0),
            ("30일 게시 · 판매확정", 1),
            ("예약 · 로테이션", 2),
        )
        if self.store_profile_id == "damine":
            band_subcategories += (("9시 마감 · 권한", 3),)
        sections: tuple[
            tuple[str, tuple[tuple[str, int, tuple[tuple[str, int], ...]], ...]], ...
        ] = (
            (
                "OS 코어",
                (
                    (
                        "📊 관제 대시보드",
                        0,
                        (("운영 개요", 0), ("⚠ 예외 승인함 (0)", 1)),
                    ),
                    (
                        "📦 통합 관리",
                        2,
                        (("전체 재고", 0), ("판매완료 · 숨김 대조", 1)),
                    ),
                ),
            ),
            (
                "판매 채널",
                (
                    (
                        "⚡ 번개장터",
                        3,
                        (
                            ("번장 작업실", 0),
                            ("⏳ 등록 대기열", 1),
                            ("상품 · 동기화", 2),
                            ("가격 · 노출 최적화", 3),
                            ("번장 급매 · 복구", 4),
                        ),
                    ),
                    (
                        "🟢 네이버밴드",
                        4,
                        band_subcategories,
                    ),
                ),
            ),
            ("시스템", (("⚙ 설정 · 로그인", 5, ()),)),
        )
        for section, entries in sections:
            section_label = QLabel(section)
            section_label.setStyleSheet("color: #7C8494; font-size: 10px; font-weight: 700;")
            self.sidebar_layout.addWidget(section_label)
            for title, stack_index, subcategories in entries:
                group = AccordionNavGroup(
                    title,
                    sidebar,
                    expandable=bool(subcategories),
                )
                self.nav_groups.append(group)
                self.nav_buttons.append(group.header_button)
                self.sidebar_layout.addWidget(group)
                if subcategories:
                    for sub_title, tab_index in subcategories:
                        group.add_subcategory(
                            sub_title,
                            lambda target_stack=stack_index, target_tab=tab_index: (
                                self._open_workspace_tab(target_stack, target_tab)
                            ),
                        )
                    group.headerClicked.connect(
                        lambda selected, expanded, target_stack=stack_index: (
                            self._on_sidebar_group_header_clicked(
                                selected, target_stack, expanded
                            )
                        )
                    )
                    group.expansionRequested.connect(
                        self._on_sidebar_group_expansion_requested
                    )
                else:
                    group.headerClicked.connect(
                        lambda _selected, _expanded, target_stack=stack_index: (
                            self._select_view(target_stack)
                        )
                    )
        self.sidebar_layout.addStretch(1)
        return sidebar

    def _select_menu(self, menu_index: int) -> None:
        if not 0 <= menu_index < len(self.nav_stack_indices):
            return
        stack_index = self.nav_stack_indices[menu_index]
        group = self.nav_groups[menu_index]
        if group.has_subcategories:
            self._open_workspace_tab(stack_index, 0)
        else:
            self._select_view(stack_index)

    def _on_sidebar_group_header_clicked(
        self,
        group: AccordionNavGroup,
        stack_index: int,
        expanded: bool,
    ) -> None:
        if expanded:
            self._open_workspace_tab(stack_index, 0)

    def _on_sidebar_group_expansion_requested(
        self, expanded_group: AccordionNavGroup
    ) -> None:
        for group in self.nav_groups:
            if group is not expanded_group:
                group.set_expanded(False)

    def _open_workspace_tab(self, stack_index: int, tab_index: int) -> None:
        if stack_index == 2:
            workspace: QWidget = self.inventory_matrix.session_tabs
        else:
            workspace = self.stack.widget(stack_index)
        if isinstance(workspace, QTabWidget) and 0 <= tab_index < workspace.count():
            workspace.setCurrentIndex(tab_index)
        self._select_view(stack_index)

    def _on_nested_tab_changed(self, stack_index: int, _tab_index: int) -> None:
        if self.stack.currentIndex() == stack_index:
            self._sync_sidebar_selection(stack_index)

    def _sync_sidebar_selection(self, stack_index: int) -> None:
        if stack_index == 6:
            active_menu = 0
        else:
            active_menu = next(
                (
                    menu_index
                    for menu_index, target_index in enumerate(self.nav_stack_indices)
                    if target_index == stack_index
                ),
                -1,
            )
        for group_index, group in enumerate(self.nav_groups):
            active = group_index == active_menu
            group.set_active(active)
            if not active:
                group.set_active_subcategory(None)
                continue
            if not group.has_subcategories:
                group.set_active_subcategory(None)
                continue
            tab_index = self._current_nested_tab_index(stack_index)
            group.set_expanded(True)
            if tab_index is None or tab_index >= len(group.sub_buttons):
                group.set_active_subcategory(None)
            else:
                group.set_active_subcategory(tab_index)

    def _current_nested_tab_index(self, stack_index: int) -> int | None:
        if stack_index == 0:
            return self.dashboard_hub.currentIndex()
        if stack_index == 2:
            return self.inventory_matrix.session_tabs.currentIndex()
        if stack_index == 3:
            return self.bunjang_workspace.currentIndex()
        if stack_index == 4:
            return self.band_workspace.currentIndex()
        return None

    def _on_bunjang_studio_subtab_changed(self, subtab_index: int) -> None:
        if subtab_index == 0:
            self.bunjang_intake_studio.refresh()
        elif subtab_index == 1:
            self.bunjang_studio.refresh()

    def _open_bunjang_studio_for_sku(self, sku_id: str) -> None:
        self._open_workspace_tab(3, 0)
        self.bunjang_studio_tabs.setCurrentIndex(1)
        if sku_id:
            self.bunjang_studio.select_sku_by_id(sku_id)

    def _open_band_studio_for_sku(self, sku_id: str) -> None:
        self._open_workspace_tab(4, 0)
        self.band_intake_studio.refresh()

    def _on_bunjang_workspace_tab_changed(self, tab_index: int) -> None:
        if self.stack.currentWidget() is not self.bunjang_workspace:
            return
        if tab_index == 0:
            self._on_bunjang_studio_subtab_changed(
                self.bunjang_studio_tabs.currentIndex()
            )
        elif tab_index == 1:
            self.bunjang_queue.refresh()
        elif tab_index == 2:
            self.inventory_matrix._reload_bunjang_session()
        elif tab_index == 3:
            self.optimization.refresh()
        elif tab_index == 4:
            self.cashflow.reload()

    def _on_band_workspace_tab_changed(self, tab_index: int) -> None:
        if self.stack.currentWidget() is not self.band_workspace:
            return
        if tab_index == 0:
            self.band_intake_studio.refresh()
        elif tab_index == 1:
            self.inventory_matrix._refresh_band_sold_table()
        elif tab_index == 2:
            self.cashflow._refresh_band_candidates()

    def _select_view(self, index: int) -> None:
        if index == 1:
            self._open_workspace_tab(3, 0)
            return
        self.stack.setCurrentIndex(index)
        snapshot = self._latest_snapshot
        if snapshot is not None and not self._bulk_work_running():
            if index == 0:
                self._bind_dashboard_snapshot(snapshot)
            self._bind_exception_snapshot(snapshot.exceptions)
        elif index == 2 and not self.inventory_matrix.has_running_task():
            self.inventory_matrix.reload()
        elif index == 3:
            self._on_bunjang_workspace_tab_changed(
                self.bunjang_workspace.currentIndex()
            )
        elif index == 4:
            self._on_band_workspace_tab_changed(self.band_workspace.currentIndex())
        elif index == 5 and not getattr(self.settings, "_login_status_loaded", True):
            self._refresh_settings_login_statuses_async()
        self._sync_sidebar_selection(index)

    def _open_unified_inventory_channel(self, channel: str) -> None:
        self._open_workspace_tab(2, 0)
        self.inventory_matrix.set_channel_filter(channel)

    def _open_registered_product(self, sku_id: str) -> None:
        """Navigate to platform management and open the focused product dialog."""
        if not sku_id:
            return
        self._select_view(2)
        dialog = IntegratedProductDialog(
            self._db,
            sku_id,
            self._runtime,
            self,
        )
        dialog.exec()
        self.inventory_matrix.reload()
        self.studio.refresh()
        self.view_model.refresh()
        QTimer.singleShot(1_200, self._prewarm_inventory_matrix)
