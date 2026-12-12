"""Independent Naver Band sales-channel workspace."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nnos.channels.band.shell_band.band_winner_mention import (
    WinnerMentionTarget,
    build_winner_mention_targets,
    format_winner_mention_comment,
)


class WinnerMentionPreviewDialog(QDialog):
    """Five-second confirmation window for confirmed winner comments."""

    def __init__(
        self,
        targets: Sequence[WinnerMentionTarget],
        on_execute: Callable[[], object],
        parent: QWidget | None = None,
        *,
        countdown_seconds: int = 5,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("낙찰자 @멘션 댓글 미리보기")
        self.resize(960, 420)
        self.targets = tuple(targets)
        self.on_execute = on_execute
        self.remaining_seconds = max(0, int(countdown_seconds))
        self.cancelled = False
        self.executed = False

        layout = QVBoxLayout(self)
        self.preview_table = QTableWidget(len(self.targets), 4, self)
        self.preview_table.setHorizontalHeaderLabels(
            ("상품명", "@닉네임", "낙찰가", "등록 댓글 미리보기")
        )
        self.preview_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.preview_table.horizontalHeader().setStretchLastSection(True)
        for row_index, target in enumerate(self.targets):
            values = (
                target.title,
                f"@{target.buyer_nickname}",
                f"{target.winning_price_krw:,}원",
                format_winner_mention_comment(
                    target.buyer_nickname, target.winning_price_krw
                ),
            )
            for column, value in enumerate(values):
                self.preview_table.setItem(
                    row_index, column, QTableWidgetItem(value)
                )
        layout.addWidget(self.preview_table, 1)

        actions = QHBoxLayout()
        self.countdown_label = QLabel(self)
        self.execute_button = QPushButton("지금 즉시 실행", self)
        self.cancel_button = QPushButton("취소", self)
        self.execute_button.clicked.connect(self._execute)
        self.cancel_button.clicked.connect(self._cancel)
        actions.addWidget(self.countdown_label)
        actions.addStretch(1)
        actions.addWidget(self.execute_button)
        actions.addWidget(self.cancel_button)
        layout.addLayout(actions)

        self.timer = QTimer(self)
        self.timer.setInterval(1_000)
        self.timer.timeout.connect(self._tick)
        self._update_countdown_label()
        if self.remaining_seconds <= 0:
            QTimer.singleShot(0, self._execute)
        else:
            self.timer.start()

    def _update_countdown_label(self) -> None:
        self.countdown_label.setText(
            f"{self.remaining_seconds}초 후 자동 실행"
        )

    def _tick(self) -> None:
        if self.cancelled or self.executed:
            self.timer.stop()
            return
        self.remaining_seconds = max(0, self.remaining_seconds - 1)
        self._update_countdown_label()
        if self.remaining_seconds == 0:
            self._execute()

    def _execute(self) -> None:
        if self.cancelled or self.executed:
            return
        self.executed = True
        self.timer.stop()
        self.accept()
        self.on_execute()

    def _cancel(self) -> None:
        self.cancelled = True
        self.timer.stop()
        self.reject()

    def closeEvent(self, event: Any) -> None:
        if not self.executed:
            self.cancelled = True
        self.timer.stop()
        super().closeEvent(event)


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
        *,
        winner_rows_provider: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        post_winner_mentions_command: Callable[..., object] | None = None,
        disposal_view: QWidget | None = None,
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
        self._winner_rows_provider = winner_rows_provider
        self._post_winner_mentions_command = post_winner_mentions_command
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
            self.winner_mention_button = QPushButton(
                "🏷 낙찰자 @멘션 댓글 일괄 등록 (5초 미리보기)"
            )
            self.winner_mention_button.setEnabled(True)
            self.winner_mention_button.clicked.connect(
                self._preview_winner_mentions
            )
            layout.addWidget(self.winner_mention_button)
        else:
            comment_close_button.setEnabled(False)
            comment_open_button.setEnabled(False)
            comment_close_button.setVisible(False)
            comment_open_button.setVisible(False)
            permission_status.setVisible(False)
            self.winner_mention_button = QPushButton(
                "🏷 낙찰자 @멘션 댓글 일괄 등록 (5초 미리보기)"
            )
            self.winner_mention_button.setEnabled(False)
            self.winner_mention_button.setVisible(False)
        layout.addStretch(1)
        self.addTab(permission_page, "🕘 9시 마감 · 댓글 권한")
        if disposal_view is not None:
            disposal_view.setVisible(True)
            self.addTab(disposal_view, "🏷 밴드 저가 처분 추천")
            self.setCurrentWidget(disposal_view)

    def _preview_winner_mentions(self) -> None:
        if self.store_profile_id != "damine":
            return
        if self._winner_rows_provider is None or self._post_winner_mentions_command is None:
            QMessageBox.information(
                self, "낙찰자 @멘션 댓글", "현재 확정 낙찰 목록 또는 실행 런타임이 없습니다."
            )
            return
        try:
            rows = tuple(self._winner_rows_provider())
            targets = build_winner_mention_targets(rows)
        except Exception as exc:
            QMessageBox.warning(
                self,
                "낙찰자 @멘션 댓글",
                f"확정 낙찰 목록을 불러오지 못했습니다: {exc}",
            )
            return
        if not targets:
            QMessageBox.information(
                self, "낙찰자 @멘션 댓글", "등록할 확정 낙찰자가 없습니다."
            )
            return

        dialog = WinnerMentionPreviewDialog(
            targets,
            lambda: self._post_winner_mentions_command(rows),
            self,
        )
        dialog.exec()


__all__ = ["BandWorkspaceView", "WinnerMentionPreviewDialog"]
