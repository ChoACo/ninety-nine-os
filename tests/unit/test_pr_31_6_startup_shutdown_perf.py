"""PR-31.6: Startup lazy loading and non-duplicate parallel shutdown tests."""

from __future__ import annotations

import inspect
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.bootstrap import NnosRuntime
from nnos.config.paths import StorageConfig
from nnos.gpu import telemetry
from nnos.hud.app import MissionControlWindow
from nnos.ledger.connection import LedgerDatabase
from nnos.transports.web_cdp import UrllibCdpHttpClient, WebCDPTransport


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-31-6-tests"])


def test_mission_control_defers_heavy_view_loads_until_visited(
    qapp: QApplication, tmp_path: Path
) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    storage = StorageConfig.load(app_root=tmp_path, ledger_db_path=db.db_path)
    login_calls: list[tuple[str, str]] = []
    fake_runtime = SimpleNamespace(
        open_channel_login=lambda ch, acc: (login_calls.append((ch, acc)) or "확인됨"),
        configure_studio_preferences=lambda _prefs: None,
        studio_background_preset="AUTO",
        force_disable_watermark=False,
        chrome_background_mode=False,
        set_chrome_background_mode=lambda _v: None,
        set_openrouter_api_key=lambda _k: None,
        set_fal_api_key=lambda _k: None,
        import_studio_folder=None,
        analyze_studio_skus=None,
        render_studio_sku=None,
        render_premium_tryon=None,
        render_openrouter_lookbook=None,
        render_studio_with_background=None,
        save_studio_sku=None,
        update_studio_shot_type=None,
        regroup_studio_sku=None,
        prepare_channel_listing=None,
        publish_bunjang_batch=None,
        hide_bunjang_skus=None,
        push_bunjang_updates=None,
        set_bunjang_hidden_batch=None,
        delete_bunjang_remote_and_ledger=None,
        record_manual_sale_outcome=None,
        enqueue_band_solo_reservations=None,
        reset_inventory_ledger=None,
        clear_all_ai_caches=None,
        diagnose_bunjang_optimizations=None,
        approve_optimization_proposal=None,
        approve_all_pending_optimization_proposals=None,
        reject_optimization_proposal=None,
        apply_approved_optimization_proposals=None,
        approve_band_disposal_reservations=None,
        channel_registry=SimpleNamespace(
            get=lambda _ch, _acc: SimpleNamespace(transport=SimpleNamespace()),
            transports=lambda: (),
        ),
    )

    window = MissionControlWindow(
        db,
        runtime=fake_runtime,  # type: ignore[arg-type]
        storage=storage,
    )
    try:
        # None of the non-initial views should have eagerly loaded on startup.
        assert window.inventory_matrix._initial_load_done is False
        assert window.studio._initial_load_done is False
        assert window.bunjang_studio._initial_load_done is False
        assert window.band_studio._initial_load_done is False
        assert window.optimization._initial_load_done is False
        assert window.settings._login_status_loaded is False
        assert login_calls == []
        # Auto DB backup should be delayed, not started immediately during __init__.
        assert window._db_backup_task is None
        assert window._db_backup_delay_timer is not None
        assert window._db_backup_delay_timer.isActive()

        # Visiting 원장 작업실 loads it lazily.
        window._select_view(1)
        assert window.studio._initial_load_done is True

        # Visiting 번장 작업실 loads it lazily.
        window._select_view(3)
        assert window.bunjang_studio._initial_load_done is True

        # Visiting 밴드 작업실 loads it lazily.
        window._select_view(4)
        assert window.band_studio._initial_load_done is True
    finally:
        window.close()
        db.close()
        _ = qapp


def test_close_transports_skips_idle_and_closes_active_cdp_in_parallel(
    tmp_path: Path,
) -> None:
    barrier = threading.Barrier(2, timeout=2.0)
    closed_ids: list[str] = []

    class _ActiveWebCDP(WebCDPTransport):
        def __init__(self, idx: int) -> None:
            super().__init__(
                channel_name="bunjang",
                account_id=f"slot{idx}",
                target_url="https://example.com",
                profile_root=tmp_path / f"active_{idx}",
                forensics_root=tmp_path / "forensics",
            )

        def has_live_or_stale_session(self) -> bool:
            return True

        def close(self) -> None:
            # Both active transports must reach the barrier concurrently.
            barrier.wait()
            closed_ids.append(self.transport_id)

    class _IdleWebCDP(WebCDPTransport):
        def __init__(self) -> None:
            super().__init__(
                channel_name="fruits",
                account_id="default",
                target_url="https://example.com",
                profile_root=tmp_path / "idle",
                forensics_root=tmp_path / "forensics",
            )

        def close(self) -> None:
            raise AssertionError("Idle transport should be skipped without calling close()")

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.channel_registry = SimpleNamespace(
        transports=lambda: (_IdleWebCDP(), _ActiveWebCDP(1), _ActiveWebCDP(2))
    )  # type: ignore[assignment]

    started = time.monotonic()
    runtime.close_transports()
    elapsed = time.monotonic() - started

    assert len(closed_ids) == 2
    assert elapsed < 1.5


def test_shutdown_can_skip_duplicate_transport_close() -> None:
    events: list[str] = []

    class _Worker:
        def shutdown(self, *, wait: bool) -> None:
            assert wait is True
            events.append("gpu")

    class _Transport:
        transport_id = "bunjang:default"

        def close(self) -> None:
            events.append("transport")

    class _Database:
        def close(self) -> None:
            events.append("db")

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.gpu_worker = _Worker()  # type: ignore[assignment]
    runtime.channel_registry = SimpleNamespace(transports=lambda: (_Transport(),))  # type: ignore[assignment]
    runtime.db = _Database()  # type: ignore[assignment]

    runtime.close_transports()
    runtime.shutdown(close_transports=False)

    assert events == ["transport", "gpu", "db"]


def test_cdp_http_default_timeout_is_tight() -> None:
    sig = inspect.signature(UrllibCdpHttpClient.get_json)
    assert sig.parameters["timeout_sec"].default == 0.25


def test_current_process_gpu_allocated_mb_skips_smi_when_no_gpu_runtime_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for mod in ("torch", "onnxruntime", "paddle"):
        monkeypatch.delitem(sys.modules, mod, raising=False)
    monkeypatch.setattr(telemetry, "_process_cached_at", 0.0)
    monkeypatch.setattr(
        telemetry,
        "_read_current_process_smi_mb",
        lambda: (_ for _ in ()).throw(AssertionError("nvidia-smi must not be called")),
    )

    assert telemetry.current_process_gpu_allocated_mb() == 0
