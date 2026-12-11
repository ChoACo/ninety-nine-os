"""Shared confirmation for inspecting a failed dedicated Chrome session."""

from __future__ import annotations

from PyQt6.QtWidgets import QMessageBox, QWidget


def prompt_open_failed_session(
    parent: QWidget,
    runtime: object,
    *,
    channel: str,
    account: str = "default",
    title: str,
    error_text: str,
) -> bool:
    """Ask whether to open the failed account's dedicated Chrome visibly."""
    session_names = {
        ("bunjang", "default"): "번개장터",
        ("band", "default"): "네이버밴드 계정 1",
        ("band", "slot2"): "네이버밴드 계정 2",
    }
    session_name = session_names.get((channel, account), f"{channel}/{account}")
    answer = QMessageBox.question(
        parent,
        title,
        f"{error_text}\n\n오류가 발생한 [{session_name}] Chrome 창을 열어 "
        "멈춘 상태를 확인하시겠습니까?",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    if answer != QMessageBox.StandardButton.Yes:
        return False
    open_login = getattr(runtime, "open_channel_login", None)
    if not callable(open_login):
        QMessageBox.warning(parent, title, "전용 Chrome 로그인 서비스가 연결되지 않았습니다.")
        return False
    try:
        open_login(channel, account)
    except Exception as exc:
        QMessageBox.warning(parent, title, f"Chrome 창을 열지 못했습니다: {exc}")
        return False
    return True
