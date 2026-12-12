"""Independent Naver Band sales-channel workspace."""

from __future__ import annotations

from PyQt6.QtWidgets import QLabel, QPushButton, QTabWidget, QVBoxLayout, QWidget


class BandWorkspaceView(QTabWidget):
    """Compose Band sales review, reservation, and guarded permission controls."""

    def __init__(
        self,
        sales_scan_view: QWidget,
        reservation_view: QWidget,
        store_profile_id: str,
        comment_close_button: QPushButton,
        comment_open_button: QPushButton,
        permission_status: QLabel,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.store_profile_id = store_profile_id
        self.sales_scan_view = sales_scan_view
        self.reservation_view = reservation_view
        self.addTab(sales_scan_view, "🟢 밴드 판매 스캔 · 확정")
        self.addTab(reservation_view, "📅 예약 발행 · 로테이션")

        permission_page = QWidget()
        layout = QVBoxLayout(permission_page)
        layout.setContentsMargins(20, 16, 20, 16)
        is_damine = store_profile_id == "damine"
        guard = QLabel(
            "다미네 계정 1 리더 전용 · 21:00 댓글 마감 / 21:30 댓글 열기 상태와 "
            "수동 실행을 관리합니다."
            if is_damine
            else "안전 가드: 댓글 권한 변경은 다미네 계정 1 리더 전용입니다. "
            "현재 스토어에서는 권한을 변경할 수 없습니다."
        )
        guard.setWordWrap(True)
        guard.setObjectName("bandPermissionGuard")
        layout.addWidget(guard)
        if is_damine:
            if not permission_status.text():
                permission_status.setText(
                    "오늘 상태: 21:00 댓글 마감 · 21:30 전체 멤버 댓글 열기 (KST)"
                )
            layout.addWidget(permission_status)
            layout.addWidget(comment_close_button)
            layout.addWidget(comment_open_button)
        else:
            comment_close_button.setEnabled(False)
            comment_open_button.setEnabled(False)
            comment_close_button.setVisible(False)
            comment_open_button.setVisible(False)
            permission_status.setVisible(False)
        layout.addStretch(1)
        self.addTab(permission_page, "🕘 9시 마감 · 댓글 권한")


__all__ = ["BandWorkspaceView"]
