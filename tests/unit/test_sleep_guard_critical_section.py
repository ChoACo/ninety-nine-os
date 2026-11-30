"""Unit tests for PR-3.1 ``SleepGuard``: nested critical sections, 18h clock jump, and hooks."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, field

import pytest

from nnos.transports.sleep_guard import (
    ES_CONTINUOUS,
    ES_SYSTEM_ACTIVE_MASK,
    ES_SYSTEM_REQUIRED,
    NoOpPowerApi,
    PowerApi,
    PowerEvent,
    SleepGuard,
    WindowsPowerApi,
    create_default_power_api,
)


@dataclass
class RecordingPowerApi:
    """Deterministic ``PowerApi`` test double recording every execution-state call."""

    calls: list[int] = field(default_factory=list)
    current_flags: int = ES_CONTINUOUS

    def set_thread_execution_state(self, flags: int) -> int:
        prev = self.current_flags
        self.current_flags = flags
        self.calls.append(flags)
        return prev


@dataclass
class FakeHealableTransport:
    """Mock transport tracking ``heal_after_sleep()`` invocations in shared event log."""

    transport_id: str
    event_log: list[str]
    fail_on_heal: bool = False
    heal_count: int = 0

    def heal_after_sleep(self) -> None:
        self.event_log.append(f"heal:{self.transport_id}")
        self.heal_count += 1
        if self.fail_on_heal:
            raise RuntimeError(f"simulated heal error on {self.transport_id}")


def test_nested_critical_section_reference_counting_and_exception_unwinding() -> None:
    """Nested critical_section calls toggle SetThreadExecutionState only at 0->1 and 1->0."""
    power_api = RecordingPowerApi()
    assert isinstance(power_api, PowerApi)
    guard = SleepGuard(power_api=power_api)

    assert guard.critical_depth == 0
    assert guard.is_in_critical_section is False
    assert ES_SYSTEM_ACTIVE_MASK == (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)

    with guard.critical_section("outbox_publish_commit") as depth_1:
        assert depth_1 == 1
        assert guard.critical_depth == 1
        assert guard.is_in_critical_section is True
        assert guard.active_reasons == ("outbox_publish_commit",)
        assert power_api.calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]

        with guard.critical_section("band_dom_verify") as depth_2:
            assert depth_2 == 2
            assert guard.critical_depth == 2
            assert guard.active_reasons == ("outbox_publish_commit", "band_dom_verify")
            # Must NOT redundantly invoke OS API on nested entry
            assert power_api.calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]

            with pytest.raises(ValueError, match="transient verify error"):
                with guard.critical_section("sqlite_checkpoint_inner") as depth_3:
                    assert depth_3 == 3
                    assert guard.critical_depth == 3
                    raise ValueError("transient verify error")

            # Inner exception unwound 3 -> 2, still inside outer sections -> sleep stays blocked!
            assert guard.critical_depth == 2
            assert guard.active_reasons == ("outbox_publish_commit", "band_dom_verify")
            assert power_api.calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]
            assert power_api.current_flags == (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)

        # Exited depth 2 -> 1: outermost critical section still active -> NOT cleared yet
        assert guard.critical_depth == 1
        assert guard.active_reasons == ("outbox_publish_commit",)
        assert power_api.calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]

    # Outermost 1 -> 0 transition restores ES_CONTINUOUS
    assert guard.critical_depth == 0
    assert guard.is_in_critical_section is False
    assert guard.active_reasons == ()
    assert power_api.calls == [
        ES_CONTINUOUS | ES_SYSTEM_REQUIRED,
        ES_CONTINUOUS,
    ]
    assert power_api.current_flags == ES_CONTINUOUS


def test_detect_clock_jump_18_hour_sleep_and_reanchoring() -> None:
    """18h wall-clock jump vs minimal monotonic advance triggers RESUMED_FROM_SLEEP (>120s)."""
    events: list[str] = []
    t_band = FakeHealableTransport(transport_id="web_cdp:band:default", event_log=events)
    guard = SleepGuard(
        power_api=NoOpPowerApi(),
        initial_wall=1_700_000_000.0,
        initial_monotonic=500.0,
        transports=(t_band,),
    )
    assert guard.last_event == PowerEvent.COLD_BOOT

    # 1. Normal active operation (60s wall, 60s monotonic -> divergence = 0.0s <= 120.0s)
    assert guard.detect_clock_jump(1_700_000_060.0, 560.0) is False
    assert guard.last_event == PowerEvent.COLD_BOOT

    # 2. Exact boundary check: 120.0s divergence must NOT false-trigger (> 120.0 required)
    assert guard.detect_clock_jump(1_700_000_181.0, 561.0, threshold_sec=120.0) is False

    # 3. 18-hour Windows sleep (23:00 -> 17:00 = 64,800s wall advance, 1.5s monotonic advance)
    eighteen_hours_sec = 18 * 3600.0
    jumped = guard.detect_clock_jump(
        1_700_000_181.0 + eighteen_hours_sec,
        562.5,
        threshold_sec=120.0,
        dispatch_on_jump=True,
    )
    assert jumped is True
    assert guard.last_event == PowerEvent.RESUMED_FROM_SLEEP
    assert t_band.heal_count == 1
    assert events == ["heal:web_cdp:band:default"]

    # 4. Subsequent normal 10s tick after wake uses the re-anchored baseline -> False
    post_wake_wall = 1_700_000_181.0 + eighteen_hours_sec
    guard.reset_clock_anchor(post_wake_wall, 562.5)
    assert guard.detect_clock_jump(post_wake_wall + 10.0, 572.5) is False


def test_suspend_and_resume_power_event_hook_ordering_and_fault_isolation() -> None:
    """SUSPEND_APPROACHING runs WAL -> VRAM -> custom; RESUMED_FROM_SLEEP heals transports first."""
    timeline: list[str] = []

    t_bunjang = FakeHealableTransport("web_cdp:bunjang:default", timeline)
    t_band = FakeHealableTransport("web_cdp:band:default", timeline)
    t_flaky = FakeHealableTransport("web_cdp:fruits:default", timeline, fail_on_heal=True)

    # Register VRAM before WAL intentionally via methods to verify SleepGuard enforces
    # strict WAL checkpoint -> GPU VRAM unload -> custom hook ordering!
    guard = SleepGuard(power_api=NoOpPowerApi())
    guard.register_vram_unload(lambda: timeline.append("gpu:unload_all"))
    guard.register_wal_checkpoint(lambda: timeline.append("sqlite:wal_checkpoint_truncate"))
    guard.on_power_event(
        PowerEvent.SUSPEND_APPROACHING,
        lambda: timeline.append("hud:notify_suspending"),
    )

    guard.register_transport(t_bunjang)
    guard.register_transport(t_flaky)
    guard.register_transport(t_band)
    guard.on_power_event(
        PowerEvent.RESUMED_FROM_SLEEP,
        lambda: timeline.append("scheduler:trigger_wake_catchup"),
    )

    suspend_report = guard.on_power_event(PowerEvent.SUSPEND_APPROACHING)
    assert suspend_report.ok is True
    assert guard.last_event == PowerEvent.SUSPEND_APPROACHING
    assert timeline == [
        "sqlite:wal_checkpoint_truncate",
        "gpu:unload_all",
        "hud:notify_suspending",
    ]

    timeline.clear()
    resume_report = guard.on_power_event(PowerEvent.RESUMED_FROM_SLEEP)
    assert guard.last_event == PowerEvent.RESUMED_FROM_SLEEP
    # Even though t_flaky raised, t_band and post-wake scheduler hook still ran in order!
    assert timeline == [
        "heal:web_cdp:bunjang:default",
        "heal:web_cdp:fruits:default",
        "heal:web_cdp:band:default",
        "scheduler:trigger_wake_catchup",
    ]
    assert resume_report.healed_transport_count == 2
    assert resume_report.ok is False
    assert len(resume_report.errors) == 1
    assert "web_cdp:fruits:default" in resume_report.errors[0]


def test_windows_power_api_and_non_windows_fallback() -> None:
    """Verify non-Windows NoOpPowerApi fallback and mock Win32 SetThreadExecutionState binding."""
    fallback = create_default_power_api(platform="linux")
    assert isinstance(fallback, NoOpPowerApi)
    assert fallback.set_thread_execution_state(ES_SYSTEM_ACTIVE_MASK) == ES_CONTINUOUS
    assert fallback.current_flags == ES_SYSTEM_ACTIVE_MASK

    observed_uints: list[int] = []

    class FakeSetThreadFn:
        argtypes: list[object] = []
        restype: object = None

        def __call__(self, c_val: ctypes.c_uint) -> int:
            observed_uints.append(int(c_val.value))
            return ES_CONTINUOUS

    class FakeKernel32:
        def __init__(self) -> None:
            self.SetThreadExecutionState = FakeSetThreadFn()

    win_api = WindowsPowerApi(kernel32_handle=FakeKernel32())
    prev = win_api.set_thread_execution_state(ES_SYSTEM_ACTIVE_MASK)
    assert prev == ES_CONTINUOUS
    assert observed_uints == [ES_SYSTEM_ACTIVE_MASK]
