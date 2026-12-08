from __future__ import annotations

from pathlib import Path
from threading import Event, get_ident

from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import QWidget

import nnos.hud.views.studio_workspace as studio_workspace_module
from nnos.hud.app import MissionControlWindow
from nnos.hud.viewmodels.mission_control_vm import MissionControlViewModel
from nnos.hud.views.studio_workspace import StudioWorkspace, _BackgroundTask


def test_matrix_timer_guard_skips_hidden_tab_and_busy_work(
    qapp: object, ledger_db: object, monkeypatch: object
) -> None:
    window = MissionControlWindow(ledger_db)  # type: ignore[arg-type]
    reloads: list[None] = []
    telemetry_refreshes: list[None] = []
    monkeypatch.setattr(window.inventory_matrix, "reload", lambda: reloads.append(None))
    monkeypatch.setattr(window.inventory_matrix, "has_running_task", lambda: False)
    monkeypatch.setattr(
        window.view_model, "refresh", lambda: telemetry_refreshes.append(None)
    )
    try:
        assert window._refresh_timer.interval() == 5_000
        window._refresh_timer.timeout.emit()
        assert telemetry_refreshes == [None]
        window._select_view(2)  # 상품 작업실
        window._refresh_matrix_if_idle()
        assert reloads == []

        window._select_view(1)  # 상품 통합 관리
        # Opening the screen loads immediately; the timer may then refresh it.
        assert len(reloads) == 1
        window._refresh_matrix_if_idle()
        assert len(reloads) == 2

        monkeypatch.setattr(window.studio, "has_running_task", lambda: True)
        window._refresh_matrix_if_idle()
        assert len(reloads) == 2
    finally:
        monkeypatch.setattr(window.studio, "has_running_task", lambda: False)
        window.close()
    _ = qapp


def test_studio_thumbnail_cache_uses_path_and_mtime(
    qapp: object, ledger_db: object, tmp_path: Path, monkeypatch: object
) -> None:
    image_path = tmp_path / "thumbnail.jpg"
    image_path.write_bytes(b"test image contents")
    loads: list[str] = []
    monkeypatch.setattr(
        studio_workspace_module,
        "load_thumbnail_pixmap",
        lambda path, *, size, radius: loads.append(path) or QPixmap(size, size),
    )
    workspace = StudioWorkspace(ledger_db)  # type: ignore[arg-type]
    try:
        first = workspace._load_cached_thumbnail(str(image_path))
        second = workspace._load_cached_thumbnail(str(image_path))
        assert first is second
        assert loads == [str(image_path)]
        assert len(workspace._thumbnail_cache) == 1
    finally:
        workspace.close()
    _ = qapp


def test_progress_reporter_throttles_but_keeps_final_completion(
    qapp: object,
) -> None:
    parent = QWidget()
    task = _BackgroundTask(lambda _report: None, parent)
    updates: list[tuple[int, int, str]] = []
    task.progress.connect(lambda current, total, label: updates.append((current, total, label)))

    task._report_progress(1, 100, "start")
    task._report_progress(2, 100, "throttled")
    task._report_progress(100, 100, "complete")

    assert updates == [(1, 100, "start"), (100, 100, "complete")]
    task.deleteLater()
    parent.close()
    _ = qapp


def test_telemetry_refresh_runs_in_worker_and_drops_busy_ticks(ledger_db: object) -> None:
    vm = MissionControlViewModel(ledger_db)  # type: ignore[arg-type]
    entered = Event()
    release = Event()
    caller_thread = get_ident()
    worker_threads: list[int] = []
    reads: list[None] = []
    original_read = vm.read_snapshot

    def slow_read() -> object:
        worker_threads.append(get_ident())
        reads.append(None)
        entered.set()
        assert release.wait(3)
        return original_read()

    vm.read_snapshot = slow_read  # type: ignore[method-assign]
    try:
        first = vm.refresh()
        assert entered.wait(2)
        second = vm.refresh()
        assert first is second
        assert len(reads) == 1
        release.set()
        first.result(timeout=3)
        assert worker_threads[0] != caller_thread
    finally:
        release.set()
        vm.close()
