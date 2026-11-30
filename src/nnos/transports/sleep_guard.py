"""Windows sleep defense, 18-hour clock-jump wake detection, and power event hooks (Layer 2).

Coordinates the daily active/sleep lifecycle (17:00~23:00 active, 23:00~17:00 S3/S0ix sleep):
1. ``critical_section(reason)``: Reference-counted nested guard invoking Windows
   ``SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)`` on outermost entry
   and restoring ``SetThreadExecutionState(ES_CONTINUOUS)`` on final exit so the OS
   does not force-suspend mid-commit or mid-submission verification.
2. ``detect_clock_jump(...)``: Detects wall-clock vs monotonic-clock divergence (> 120s)
   characteristic of returning from multi-hour OS sleep.
3. ``on_power_event(event)``: Deterministic hook registration & execution:
   - ``SUSPEND_APPROACHING``: flushes SQLite WAL checkpoint -> unloads GPU VRAM -> custom hooks.
   - ``RESUMED_FROM_SLEEP``: triggers ``heal_after_sleep()`` on registered transports -> hooks.
   - ``COLD_BOOT``: runs cold-boot initialization hooks.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, overload, runtime_checkable

logger = logging.getLogger(__name__)

# Windows Kernel32 SetThreadExecutionState bitflags
ES_CONTINUOUS: int = 0x80000000
ES_SYSTEM_REQUIRED: int = 0x00000001
ES_SYSTEM_ACTIVE_MASK: int = ES_CONTINUOUS | ES_SYSTEM_REQUIRED

DEFAULT_CLOCK_JUMP_THRESHOLD_SEC: float = 120.0


class PowerEvent(StrEnum):
    """Canonical host power lifecycle transitions."""

    COLD_BOOT = "COLD_BOOT"
    SUSPEND_APPROACHING = "SUSPEND_APPROACHING"
    RESUMED_FROM_SLEEP = "RESUMED_FROM_SLEEP"


@runtime_checkable
class PowerApi(Protocol):
    """Injectable OS power-state backend allowing deterministic tests on any platform."""

    def set_thread_execution_state(self, flags: int) -> int:
        """Apply Windows execution state bitflags and return previous state (or non-zero ok)."""
        ...


@runtime_checkable
class SleepHealable(Protocol):
    """Structural protocol satisfied by ``Transport`` instances registered with ``SleepGuard``."""

    def heal_after_sleep(self) -> Any:
        """Recover transport connectivity after OS resume."""
        ...


class NoOpPowerApi:
    """Safe non-Windows / headless fallback recording execution state transitions in memory."""

    def __init__(self) -> None:
        self._state: int = ES_CONTINUOUS

    @property
    def current_flags(self) -> int:
        """Return the most recently applied execution state flags."""
        return self._state

    def set_thread_execution_state(self, flags: int) -> int:
        previous = self._state
        self._state = int(flags) & 0xFFFFFFFF
        return previous


class WindowsPowerApi:
    """Win32 ``kernel32.SetThreadExecutionState`` adapter."""

    def __init__(self, kernel32_handle: Any | None = None) -> None:
        if kernel32_handle is not None:
            self._kernel32 = kernel32_handle
        else:
            windll = getattr(ctypes, "windll", None)
            if windll is None or not hasattr(windll, "kernel32"):
                raise OSError("ctypes.windll.kernel32 is unavailable on this platform")
            self._kernel32 = windll.kernel32
        fn = self._kernel32.SetThreadExecutionState
        fn.argtypes = [ctypes.c_uint]
        fn.restype = ctypes.c_uint
        self._fn = fn

    def set_thread_execution_state(self, flags: int) -> int:
        result = int(self._fn(ctypes.c_uint(int(flags) & 0xFFFFFFFF)))
        if result == 0:
            raise OSError(f"SetThreadExecutionState(0x{flags:08X}) returned NULL (0)")
        return result


def create_default_power_api(*, platform: str | None = None) -> PowerApi:
    """Return ``WindowsPowerApi`` on ``win32`` when available, otherwise ``NoOpPowerApi``."""
    active_platform = sys.platform if platform is None else platform
    if active_platform == "win32":
        try:
            return WindowsPowerApi()
        except Exception:
            logger.warning(
                "Falling back to NoOpPowerApi: Win32 SetThreadExecutionState unavailable"
            )
    return NoOpPowerApi()


PowerCallback = Callable[[], Any]


@dataclass(frozen=True, slots=True)
class PowerEventReport:
    """Execution summary returned when ``SleepGuard`` dispatches a ``PowerEvent``."""

    event: PowerEvent
    executed_steps: tuple[str, ...] = ()
    healed_transport_count: int = 0
    errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """Return ``True`` when every registered callback and transport heal succeeded."""
        return len(self.errors) == 0


@dataclass(slots=True)
class _NamedHook:
    name: str
    callback: PowerCallback
    metadata: dict[str, Any] = field(default_factory=dict)


class SleepGuard:
    """Coordinates critical-section sleep blocking, wake clock-jump detection, and power hooks."""

    def __init__(
        self,
        *,
        power_api: PowerApi | None = None,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
        initial_wall: float | None = None,
        initial_monotonic: float | None = None,
        wal_checkpoint: PowerCallback | None = None,
        vram_unload: PowerCallback | None = None,
        transports: Sequence[SleepHealable] | None = None,
    ) -> None:
        self._power_api: PowerApi = (
            power_api if power_api is not None else create_default_power_api()
        )
        self._wall_clock = wall_clock
        self._monotonic_clock = monotonic_clock

        self._last_wall: float = (
            float(initial_wall) if initial_wall is not None else float(self._wall_clock())
        )
        self._last_monotonic: float = (
            float(initial_monotonic)
            if initial_monotonic is not None
            else float(self._monotonic_clock())
        )
        self._last_event: PowerEvent = PowerEvent.COLD_BOOT

        self._lock = threading.RLock()
        self._critical_depth: int = 0
        self._active_reasons: list[str] = []

        self._wal_checkpoint_hooks: list[_NamedHook] = []
        self._vram_unload_hooks: list[_NamedHook] = []
        self._transports: list[SleepHealable] = []
        self._event_hooks: dict[PowerEvent, list[_NamedHook]] = {
            event: [] for event in PowerEvent
        }

        if wal_checkpoint is not None:
            self.register_wal_checkpoint(wal_checkpoint)
        if vram_unload is not None:
            self.register_vram_unload(vram_unload)
        if transports is not None:
            for transport in transports:
                self.register_transport(transport)

    @property
    def power_api(self) -> PowerApi:
        """Return the underlying ``PowerApi`` backend."""
        return self._power_api

    @property
    def critical_depth(self) -> int:
        """Current nesting depth of active ``critical_section`` contexts."""
        with self._lock:
            return self._critical_depth

    @property
    def is_in_critical_section(self) -> bool:
        """Return ``True`` if at least one ``critical_section`` is currently active."""
        with self._lock:
            return self._critical_depth > 0

    @property
    def active_reasons(self) -> tuple[str, ...]:
        """Return the stack of active ``critical_section`` reason labels."""
        with self._lock:
            return tuple(self._active_reasons)

    @property
    def last_event(self) -> PowerEvent:
        """Return the most recently observed or dispatched ``PowerEvent``."""
        with self._lock:
            return self._last_event

    @property
    def registered_transports(self) -> tuple[SleepHealable, ...]:
        """Return registered transports in registration order."""
        with self._lock:
            return tuple(self._transports)

    @contextmanager
    def critical_section(self, reason: str) -> Iterator[int]:
        """Prevent forced OS sleep during commit/submission verification with nested ref-counting.

        Calls ``SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)`` only on the
        outermost ``0 -> 1`` transition and restores ``SetThreadExecutionState(ES_CONTINUOUS)``
        only when the outermost ``1 -> 0`` transition completes.
        """
        normalized_reason = reason.strip()
        if not normalized_reason:
            raise ValueError("critical_section reason must be non-empty")

        with self._lock:
            if self._critical_depth == 0:
                self._power_api.set_thread_execution_state(ES_SYSTEM_ACTIVE_MASK)
            self._critical_depth += 1
            self._active_reasons.append(normalized_reason)
            current_depth = self._critical_depth

        try:
            yield current_depth
        finally:
            with self._lock:
                self._critical_depth -= 1
                if self._active_reasons:
                    # Remove matching most-recent reason to tolerate out-of-order async exits
                    for idx in range(len(self._active_reasons) - 1, -1, -1):
                        if self._active_reasons[idx] == normalized_reason:
                            self._active_reasons.pop(idx)
                            break
                if self._critical_depth == 0:
                    try:
                        self._power_api.set_thread_execution_state(ES_CONTINUOUS)
                    except Exception:
                        logger.exception("Failed to restore ES_CONTINUOUS after critical_section")

    def reset_clock_anchor(
        self,
        wall_now: float | None = None,
        monotonic_now: float | None = None,
    ) -> None:
        """Explicitly re-anchor the wall/monotonic clock baseline."""
        with self._lock:
            self._last_wall = float(self._wall_clock() if wall_now is None else wall_now)
            self._last_monotonic = float(
                self._monotonic_clock() if monotonic_now is None else monotonic_now
            )

    def detect_clock_jump(
        self,
        wall_now: float | None = None,
        monotonic_now: float | None = None,
        threshold_sec: float = DEFAULT_CLOCK_JUMP_THRESHOLD_SEC,
        *,
        dispatch_on_jump: bool = False,
    ) -> bool:
        """Detect ``RESUMED_FROM_SLEEP`` when wall-clock outpaces monotonic-clock by > threshold.

        During multi-hour S3/Modern Standby (e.g., 23:00 -> 17:00 = 18 hours = 64,800s),
        wall clock jumps by ~64,800s while monotonic runtime advances minimally, yielding
        ``(wall_delta - monotonic_delta) > threshold_sec``.
        """
        if threshold_sec <= 0:
            raise ValueError(f"threshold_sec must be > 0, got {threshold_sec}")

        should_dispatch = False
        with self._lock:
            w_now = float(self._wall_clock() if wall_now is None else wall_now)
            m_now = float(self._monotonic_clock() if monotonic_now is None else monotonic_now)

            wall_delta = w_now - self._last_wall
            mono_delta = m_now - self._last_monotonic

            self._last_wall = w_now
            self._last_monotonic = m_now

            divergence_sec = wall_delta - mono_delta
            jumped = divergence_sec > float(threshold_sec)
            if jumped:
                self._last_event = PowerEvent.RESUMED_FROM_SLEEP
                should_dispatch = dispatch_on_jump

        if should_dispatch:
            self.on_power_event(PowerEvent.RESUMED_FROM_SLEEP)
        return jumped

    def register_wal_checkpoint(
        self,
        callback: PowerCallback,
        *,
        name: str = "sqlite_wal_checkpoint",
    ) -> None:
        """Register a SQLite WAL checkpoint hook invoked first on ``SUSPEND_APPROACHING``."""
        with self._lock:
            self._wal_checkpoint_hooks.append(_NamedHook(name=name, callback=callback))

    def register_vram_unload(
        self,
        callback: PowerCallback,
        *,
        name: str = "gpu_vram_unload",
    ) -> None:
        """Register a GPU VRAM unload hook invoked after WAL checkpoint before sleep."""
        with self._lock:
            self._vram_unload_hooks.append(_NamedHook(name=name, callback=callback))

    def register_transport(self, transport: SleepHealable) -> None:
        """Register a transport whose ``heal_after_sleep()`` runs on ``RESUMED_FROM_SLEEP``."""
        with self._lock:
            if all(existing is not transport for existing in self._transports):
                self._transports.append(transport)

    def unregister_transport(self, transport: SleepHealable) -> bool:
        """Remove a previously registered transport."""
        with self._lock:
            for idx, existing in enumerate(self._transports):
                if existing is transport:
                    self._transports.pop(idx)
                    return True
            return False

    def register_hook(
        self,
        event: PowerEvent,
        callback: PowerCallback,
        *,
        name: str | None = None,
    ) -> PowerCallback:
        """Register a custom callback for ``event`` in FIFO order."""
        hook_name = name or getattr(callback, "__name__", None) or f"{event.value.lower()}_hook"
        with self._lock:
            self._event_hooks[event].append(_NamedHook(name=str(hook_name), callback=callback))
        return callback

    @overload
    def on_power_event(
        self,
        event: PowerEvent,
        callback: None = None,
    ) -> PowerEventReport: ...

    @overload
    def on_power_event(
        self,
        event: PowerEvent,
        callback: PowerCallback,
    ) -> PowerCallback: ...

    def on_power_event(
        self,
        event: PowerEvent,
        callback: PowerCallback | None = None,
    ) -> PowerEventReport | PowerCallback:
        """Register a hook when ``callback`` is provided, or execute ``event`` when omitted.

        Execution order:
        - ``SUSPEND_APPROACHING``:
          1. SQLite WAL checkpoint callbacks
          2. GPU VRAM unload callbacks
          3. Custom ``SUSPEND_APPROACHING`` hooks
        - ``RESUMED_FROM_SLEEP``:
          1. Registered transports' ``heal_after_sleep()``
          2. Custom ``RESUMED_FROM_SLEEP`` hooks
        - ``COLD_BOOT``:
          1. Custom ``COLD_BOOT`` hooks
        """
        if callback is not None:
            return self.register_hook(event, callback)

        with self._lock:
            self._last_event = event
            wal_hooks = list(self._wal_checkpoint_hooks)
            vram_hooks = list(self._vram_unload_hooks)
            transports = list(self._transports)
            custom_hooks = list(self._event_hooks[event])

        executed_steps: list[str] = []
        errors: list[str] = []
        healed_count = 0

        def _run_hook(hook: _NamedHook) -> None:
            try:
                hook.callback()
                executed_steps.append(hook.name)
            except Exception as exc:
                logger.exception("PowerEvent %s hook '%s' failed", event.value, hook.name)
                errors.append(f"{hook.name}: {exc}")

        if event == PowerEvent.SUSPEND_APPROACHING:
            for hook in wal_hooks:
                _run_hook(hook)
            for hook in vram_hooks:
                _run_hook(hook)
            for hook in custom_hooks:
                _run_hook(hook)
        elif event == PowerEvent.RESUMED_FROM_SLEEP:
            for idx, transport in enumerate(transports):
                t_id = str(getattr(transport, "transport_id", f"transport_{idx}"))
                step_label = f"heal_after_sleep:{t_id}"
                try:
                    transport.heal_after_sleep()
                    executed_steps.append(step_label)
                    healed_count += 1
                except Exception as exc:
                    logger.exception("Transport '%s' failed heal_after_sleep()", t_id)
                    errors.append(f"{step_label}: {exc}")
            for hook in custom_hooks:
                _run_hook(hook)
            self.reset_clock_anchor()
        elif event == PowerEvent.COLD_BOOT:
            for hook in custom_hooks:
                _run_hook(hook)

        return PowerEventReport(
            event=event,
            executed_steps=tuple(executed_steps),
            healed_transport_count=healed_count,
            errors=tuple(errors),
        )
