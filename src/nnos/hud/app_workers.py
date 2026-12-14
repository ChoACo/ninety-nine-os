"""Background QThread workers and payload helpers for MissionControlWindow (PR-79)."""

from __future__ import annotations

import logging
from collections.abc import Callable

from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import QWidget

from nnos.hud.viewmodels.mission_control_vm import MissionControlSnapshot
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine, ClockworkGear
from nnos.orchestrator.session_coordinator import (
    ChannelSessionCoordinator,
    run_with_user_session,
)

ProgressReporter = Callable[[int, int, str], None]

logger = logging.getLogger(__name__)


def format_gpu_label(snapshot: MissionControlSnapshot) -> str:
    """Format the live system GPU values shown in the master bar."""
    gpu_name = snapshot.gpu_name.replace("NVIDIA GeForce ", "").replace("NVIDIA ", "")
    label = (
        f"{gpu_name} · GPU {snapshot.gpu_util_pct}% · "
        f"{snapshot.gpu_allocated_mb:,}/{snapshot.gpu_total_mb:,} MB"
    )
    return label


class _SessionPrewarmTask(QThread):
    """Open Bunjang role tabs and Naver Band sessions without blocking HUD startup."""

    completed = pyqtSignal(bool, str, arguments=())

    def __init__(
        self,
        transport: object,
        parent: QWidget,
        *,
        warm_role_tabs: Callable[[], object] | None = None,
        warm_band_sessions: Callable[[], object] | None = None,
        store_label: str = "",
    ) -> None:
        super().__init__(parent)
        self._transport = transport
        self._warm_role_tabs = warm_role_tabs
        self._warm_band_sessions = warm_band_sessions
        self._store_label = store_label

    def run(self) -> None:
        prefix = f"[{self._store_label}] " if self._store_label else ""
        bunjang_ok = False
        band_ok = False
        errors: list[str] = []
        try:
            self._transport.open()  # type: ignore[attr-defined]
            if callable(self._warm_role_tabs):
                self._warm_role_tabs()
            bunjang_ok = True
        except Exception as exc:
            errors.append(f"번개장터: {exc}")
        if callable(self._warm_band_sessions):
            try:
                self._warm_band_sessions()
                band_ok = True
            except Exception as exc:
                errors.append(f"네이버밴드: {exc}")
        if bunjang_ok and (band_ok or not callable(self._warm_band_sessions)):
            if callable(self._warm_band_sessions):
                self.completed.emit(
                    True,
                    f"{prefix}번개장터 멀티탭 · 네이버밴드 백그라운드 세션 예열 완료",
                )
            else:
                self.completed.emit(
                    True,
                    f"{prefix}번개장터 병렬 멀티탭 백그라운드 예열 완료",
                )
        elif bunjang_ok or band_ok:
            done = "번개장터" if bunjang_ok else "네이버밴드"
            self.completed.emit(
                True,
                f"{prefix}{done} 예열 완료 (일부 보류: {'; '.join(errors)})",
            )
        else:
            self.completed.emit(
                False,
                f"{prefix}백그라운드 세션 예열 보류: {'; '.join(errors)}",
            )


class _RuntimeTask(QThread):
    """Run a Bunjang runtime operation without blocking the HUD thread."""

    progress = pyqtSignal(int, int, str, arguments=())
    completed = pyqtSignal(bool, object, arguments=())

    def __init__(
        self,
        operation: Callable[[ProgressReporter], object],
        parent: QWidget,
        label: str,
        *,
        session_coordinator: ChannelSessionCoordinator | None = None,
        channel_scope: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._operation = operation
        self._label = label
        self._session_coordinator = session_coordinator
        self._channel_scope = channel_scope

    def run(self) -> None:
        try:
            self.progress.emit(0, 0, self._label)
            result = run_with_user_session(
                self._session_coordinator,
                self._channel_scope,
                lambda: self._operation(self.progress.emit),
            )
        except Exception as exc:
            self.completed.emit(False, f"{type(exc).__name__}: {exc}")
        else:
            self.completed.emit(True, result)


class _ClockworkWorker(QThread):
    finished_result = pyqtSignal(object)

    def __init__(
        self,
        engine: AutonomousClockworkEngine,
        gear: ClockworkGear,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._engine = engine
        self._gear = gear

    def run(self) -> None:
        result = self._engine.run_gear(self._gear)
        self.finished_result.emit(result)


def _sku_ids_from_payload(payload: object) -> tuple[str, ...]:
    if isinstance(payload, str):
        return (payload,) if payload else ()
    if isinstance(payload, (list, tuple, set, frozenset)):
        return tuple(dict.fromkeys(str(item) for item in payload if str(item)))
    return ()
