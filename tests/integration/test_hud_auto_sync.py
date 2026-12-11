from __future__ import annotations

from PyQt6.QtTest import QTest

from nnos.hud.app import MissionControlWindow


class _FakeRuntime:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def run_bunjang_sync_sold(self) -> dict[str, int]:
        self.calls.append("sold")
        return {"newly_sold_count": 0}

    def sync_bunjang_live_listings(self) -> dict[str, int]:
        self.calls.append("listings")
        return {"matched_count": 0}


def test_auto_sync_skips_silently_while_another_bunjang_task_runs(
    qapp: object, ledger_db: object
) -> None:
    window = MissionControlWindow(ledger_db)  # type: ignore[arg-type]
    runtime = _FakeRuntime()
    window._runtime = runtime  # type: ignore[assignment]
    window._bunjang_task = object()  # type: ignore[assignment]
    window.dashboard.auto_sync_toggle.setChecked(True)

    window._run_auto_sync()

    assert runtime.calls == []
    assert "건너뜀" in window.dashboard.auto_sync_status.text()
    window._bunjang_task = None
    window.close()
    _ = qapp


def test_auto_sync_runs_async_when_idle_and_refreshes_views(
    qapp: object, ledger_db: object
) -> None:
    window = MissionControlWindow(ledger_db)  # type: ignore[arg-type]
    runtime = _FakeRuntime()
    window._runtime = runtime  # type: ignore[assignment]
    window.dashboard.auto_sync_toggle.setChecked(True)

    window._run_auto_sync()
    assert window._bunjang_task is not None
    for _ in range(500):
        QTest.qWait(10)
        if window._bunjang_task is None:
            break
    else:
        raise AssertionError("Auto sync task did not finish")

    assert runtime.calls == ["sold", "listings"]
    assert "마지막 자동 동기화" in window.dashboard.auto_sync_status.text()
    assert "다음 예정" in window.dashboard.auto_sync_status.text()
    window.close()
    _ = qapp
