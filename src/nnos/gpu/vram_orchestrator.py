"""VRAM tier orchestrator and CUDA backend protocol for local 16GB GPU offloading (Layer 1.5).

Manages mutually exclusive / coexisting VRAM budgets on RTX 5060 Ti 16GB (Blackwell ``sm_120``):
- ``TIER_A_PERCEPTION`` (~2.2GB: SigLIP + local Label OCR) and ``TIER_B_STUDIO`` (~2.0GB: BiRefNet)
  may coexist (~4.2GB total).
- ``TIER_C_VTON`` (~9.5GB: CatVTON) is strictly exclusive: entering ``TIER_C_VTON`` force-unloads
  all ``TIER_A``/``TIER_B`` models, runs ``gc.collect() -> synchronize() -> empty_cache()``, and
  verifies ``free_mb >= 11_000`` before allowing VTON model weights onto the device.
- Lazy runtime imports keep ``nnos.gpu`` fully importable and testable when ``torch`` is absent.
"""

from __future__ import annotations

import gc
import importlib
import logging
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from nnos.config.paths import StorageConfig, apply_model_cache_environment
from nnos.gpu.telemetry import (
    SystemGpuMetrics,
    current_process_gpu_allocated_mb,
    is_external_gpu_busy,
    read_system_gpu_metrics,
)

logger = logging.getLogger(__name__)

_BYTES_PER_MB: int = 1_024 * 1_024

TIER_C_MIN_FREE_VRAM_MB: int = 11_000
MIN_BLACKWELL_CUDA_VERSION: tuple[int, int] = (12, 8)


class GPUTier(StrEnum):
    """Local 16GB VRAM allocation tiers."""

    NONE = "NONE"
    TIER_A_PERCEPTION = "TIER_A_PERCEPTION"
    TIER_B_STUDIO = "TIER_B_STUDIO"
    TIER_C_VTON = "TIER_C_VTON"


TIER_NOMINAL_VRAM_MB: Mapping[GPUTier, int] = MappingProxyType(
    {
        GPUTier.NONE: 0,
        GPUTier.TIER_A_PERCEPTION: 2_200,
        GPUTier.TIER_B_STUDIO: 2_000,
        GPUTier.TIER_C_VTON: 9_500,
    }
)

DEFAULT_IDLE_TIMEOUTS_SEC: Mapping[GPUTier, float] = MappingProxyType(
    {
        GPUTier.TIER_C_VTON: 60.0,
        GPUTier.TIER_B_STUDIO: 120.0,
        GPUTier.TIER_A_PERCEPTION: 600.0,
    }
)

_COEXISTING_LIGHT_TIERS: frozenset[GPUTier] = frozenset(
    {GPUTier.TIER_A_PERCEPTION, GPUTier.TIER_B_STUDIO}
)


class GpuError(RuntimeError):
    """Base error for local GPU orchestration and isolated worker execution."""


class VramInsufficientError(GpuError):
    """Raised when free VRAM after cleanup is below the safe pre-flight floor."""

    def __init__(
        self,
        *,
        target_tier: GPUTier,
        required_mb: int,
        free_mb: int,
        detail: str = "",
    ) -> None:
        self.target_tier = target_tier
        self.required_mb = int(required_mb)
        self.free_mb = int(free_mb)
        suffix = f" ({detail})" if detail else ""
        super().__init__(
            f"Insufficient free VRAM for {target_tier.value}: "
            f"required >= {self.required_mb} MB, available {self.free_mb} MB{suffix}"
        )


class GpuOomError(GpuError):
    """Raised after CUDA OOM is caught and ``unload_all()`` emergency recovery completes."""

    def __init__(
        self,
        message: str,
        *,
        failed_tier: GPUTier = GPUTier.NONE,
        unloaded_models: tuple[str, ...] = (),
    ) -> None:
        self.failed_tier = failed_tier
        self.unloaded_models = unloaded_models
        super().__init__(message)


def is_cuda_oom_error(exc: BaseException) -> bool:
    """Detect PyTorch/CUDA Out-Of-Memory exceptions without importing ``torch``."""
    if isinstance(exc, VramInsufficientError):
        return False
    if isinstance(exc, GpuOomError):
        return True

    cls_name = type(exc).__name__.casefold()
    if "outofmemory" in cls_name or "cudaoom" in cls_name:
        return True

    if isinstance(exc, RuntimeError | MemoryError):
        msg = str(exc).casefold()
        if any(
            phrase in msg
            for phrase in (
                "cuda out of memory",
                "cuda error: out of memory",
                "vram out of memory",
                "gpu out of memory",
                "cublas_status_alloc_failed",
                "cudnn_status_alloc_failed",
            )
        ):
            return True
        if "out of memory" in msg and any(
            token in msg for token in ("cuda", "gpu", "vram", "torch", "cublas", "cudnn", "alloc")
        ):
            return True
    return False


@dataclass(frozen=True, slots=True)
class CudaDeviceInfo:
    """Hardware and runtime descriptor for a CUDA device or CPU fallback."""

    name: str
    compute_capability: str
    cuda_version: str | None
    device_index: int = 0
    compute_capability_major_minor: tuple[int, int] = (0, 0)


@dataclass(frozen=True, slots=True)
class VramSnapshot:
    """Point-in-time GPU memory telemetry in integer megabytes (MiB)."""

    allocated_mb: int
    reserved_mb: int
    free_mb: int
    total_mb: int

    def to_dict(self) -> dict[str, int]:
        """Serialize snapshot fields as a plain integer dictionary."""
        return {
            "allocated_mb": self.allocated_mb,
            "reserved_mb": self.reserved_mb,
            "free_mb": self.free_mb,
            "total_mb": self.total_mb,
        }


@dataclass(frozen=True, slots=True)
class BlackwellCompatibilityReport:
    """Compatibility verdict for RTX 5060 Ti (Blackwell ``sm_120``) vs PyTorch CUDA build."""

    is_blackwell_sm120: bool
    is_compatible: bool
    should_fallback_to_cpu: bool
    device_name: str
    compute_capability: str
    cuda_version: str | None
    warning_reason: str | None


def parse_cuda_version(raw_version: str | None) -> tuple[int, int] | None:
    """Extract ``(major, minor)`` integers from a CUDA runtime string such as ``'12.8'``."""
    if raw_version is None:
        return None
    match = re.search(r"(\d+)\.(\d+)", raw_version.strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def check_blackwell_sm120_compatibility(
    device_info: CudaDeviceInfo,
    *,
    min_cuda_version: tuple[int, int] = MIN_BLACKWELL_CUDA_VERSION,
) -> BlackwellCompatibilityReport:
    """Inspect whether a Blackwell ``sm_120`` GPU has the required PyTorch ``cu128+`` build.

    RTX 5060 Ti (Blackwell ``sm_120``) lacks PTX/SASS kernels in PyTorch builds compiled
    against CUDA < 12.8. When detected, returns a clear warning and CPU fallback reason.
    """
    normalized_arch = device_info.compute_capability.strip().lower()
    major, minor = device_info.compute_capability_major_minor
    is_sm120 = normalized_arch == "sm_120" or (major == 12 and minor == 0)

    if not is_sm120:
        return BlackwellCompatibilityReport(
            is_blackwell_sm120=False,
            is_compatible=True,
            should_fallback_to_cpu=False,
            device_name=device_info.name,
            compute_capability=device_info.compute_capability,
            cuda_version=device_info.cuda_version,
            warning_reason=None,
        )

    parsed_cuda = parse_cuda_version(device_info.cuda_version)
    min_str = f"{min_cuda_version[0]}.{min_cuda_version[1]}"
    if parsed_cuda is None or parsed_cuda < min_cuda_version:
        detected_label = device_info.cuda_version or "none"
        reason = (
            f"Blackwell GPU '{device_info.name}' (compute capability sm_120) requires "
            f"PyTorch built with CUDA >= {min_str} (cu128+), but detected CUDA={detected_label}. "
            "Falling back to CpuFallbackBackend to prevent invalid kernel image errors."
        )
        return BlackwellCompatibilityReport(
            is_blackwell_sm120=True,
            is_compatible=False,
            should_fallback_to_cpu=True,
            device_name=device_info.name,
            compute_capability=device_info.compute_capability,
            cuda_version=device_info.cuda_version,
            warning_reason=reason,
        )

    return BlackwellCompatibilityReport(
        is_blackwell_sm120=True,
        is_compatible=True,
        should_fallback_to_cpu=False,
        device_name=device_info.name,
        compute_capability=device_info.compute_capability,
        cuda_version=device_info.cuda_version,
        warning_reason=None,
    )


@runtime_checkable
class GpuModelHandle(Protocol):
    """Lifecycle handle for a local GPU model managed by ``VRAMOrchestrator``."""

    @property
    def model_id(self) -> str:
        """Unique identifier for this model instance."""
        ...

    @property
    def tier(self) -> GPUTier:
        """Assigned VRAM tier (``TIER_A_PERCEPTION``, ``TIER_B_STUDIO``, or ``TIER_C_VTON``)."""
        ...

    @property
    def estimated_vram_mb(self) -> int:
        """Nominal VRAM footprint in MiB."""
        ...

    def load(self) -> None:
        """Materialize model weights onto the target device."""
        ...

    def unload(self) -> None:
        """Release model weights and references from the target device."""
        ...


@runtime_checkable
class CudaBackend(Protocol):
    """Abstract CUDA runtime contract allowing zero-torch testing and CPU fallback."""

    def is_available(self) -> bool:
        """Return ``True`` if a compatible CUDA GPU is ready for execution."""
        ...

    def device_info(self) -> CudaDeviceInfo:
        """Return device name, ``sm_XX`` compute capability, and CUDA version."""
        ...

    def vram_snapshot_mb(self) -> VramSnapshot:
        """Return ``(allocated_mb, reserved_mb, free_mb, total_mb)`` snapshot."""
        ...

    def synchronize(self) -> None:
        """Block until all queued kernels on the device stream complete."""
        ...

    def empty_cache(self) -> None:
        """Release cached unoccupied blocks from the allocator back to the driver."""
        ...


class CpuFallbackBackend:
    """Deterministic no-op CUDA backend used when ``torch``/CUDA is absent or incompatible."""

    def __init__(
        self,
        fallback_reason: str = "CUDA runtime unavailable; using CPU fallback",
    ) -> None:
        self._fallback_reason = fallback_reason

    @property
    def fallback_reason(self) -> str:
        """Diagnostic reason explaining why GPU execution fell back to CPU."""
        return self._fallback_reason

    def is_available(self) -> bool:
        return False

    def device_info(self) -> CudaDeviceInfo:
        return CudaDeviceInfo(
            name="CPU Fallback",
            compute_capability="cpu",
            cuda_version=None,
            device_index=0,
            compute_capability_major_minor=(0, 0),
        )

    def vram_snapshot_mb(self) -> VramSnapshot:
        return VramSnapshot(allocated_mb=0, reserved_mb=0, free_mb=0, total_mb=0)

    def synchronize(self) -> None:
        return None

    def empty_cache(self) -> None:
        return None


class PyTorchCudaBackend:
    """Lazy-imported PyTorch CUDA backend with RTX 5060 Ti (``sm_120``) ``cu128+`` guard."""

    def __init__(
        self,
        device_index: int = 0,
        *,
        torch_module: Any | None = None,
        allow_incompatible_blackwell: bool = False,
    ) -> None:
        if device_index < 0:
            raise ValueError(f"device_index must be >= 0, got {device_index}")
        self._device_index = int(device_index)
        self._injected_torch = torch_module
        self._loaded_torch: Any | None = None
        self._import_failed = False
        self._fallback_reason: str | None = None
        self._allow_incompatible_blackwell = allow_incompatible_blackwell

    def _resolve_torch(self) -> Any | None:
        if self._injected_torch is not None:
            return self._injected_torch
        if self._loaded_torch is not None:
            return self._loaded_torch
        if self._import_failed:
            return None
        try:
            self._loaded_torch = importlib.import_module("torch")
        except ImportError as exc:
            self._import_failed = True
            self._fallback_reason = f"PyTorch ('torch') is not installed: {exc}"
            return None
        return self._loaded_torch

    @property
    def fallback_reason(self) -> str | None:
        """Return fallback/incompatibility reason if ``is_available()`` is ``False``."""
        _ = self.is_available()
        return self._fallback_reason

    def _raw_device_info(self, torch_mod: Any) -> CudaDeviceInfo:
        cuda_ver_raw = getattr(getattr(torch_mod, "version", None), "cuda", None)
        cuda_ver = str(cuda_ver_raw) if cuda_ver_raw is not None else None
        raw_name = str(torch_mod.cuda.get_device_name(self._device_index))
        cap_tuple = torch_mod.cuda.get_device_capability(self._device_index)
        major, minor = int(cap_tuple[0]), int(cap_tuple[1])
        arch_tag = f"sm_{major}{minor}"
        return CudaDeviceInfo(
            name=raw_name,
            compute_capability=arch_tag,
            cuda_version=cuda_ver,
            device_index=self._device_index,
            compute_capability_major_minor=(major, minor),
        )

    def compatibility_report(self) -> BlackwellCompatibilityReport:
        """Evaluate Blackwell ``sm_120`` vs ``cu128+`` compatibility for the active device."""
        return check_blackwell_sm120_compatibility(self.device_info())

    def is_available(self) -> bool:
        torch_mod = self._resolve_torch()
        if torch_mod is None:
            return False
        cuda_mod = getattr(torch_mod, "cuda", None)
        if cuda_mod is None or not bool(cuda_mod.is_available()):
            self._fallback_reason = "torch.cuda.is_available() returned False"
            return False

        info = self._raw_device_info(torch_mod)
        report = check_blackwell_sm120_compatibility(info)
        if report.should_fallback_to_cpu and not self._allow_incompatible_blackwell:
            self._fallback_reason = report.warning_reason
            return False

        self._fallback_reason = None
        return True

    def device_info(self) -> CudaDeviceInfo:
        torch_mod = self._resolve_torch()
        if torch_mod is None:
            return CudaDeviceInfo(
                name="Unavailable (torch not installed)",
                compute_capability="cpu",
                cuda_version=None,
                device_index=self._device_index,
                compute_capability_major_minor=(0, 0),
            )
        cuda_mod = getattr(torch_mod, "cuda", None)
        cuda_ver_raw = getattr(getattr(torch_mod, "version", None), "cuda", None)
        cuda_ver = str(cuda_ver_raw) if cuda_ver_raw is not None else None
        if cuda_mod is None or not bool(cuda_mod.is_available()):
            return CudaDeviceInfo(
                name="Unavailable (CUDA inactive)",
                compute_capability="cpu",
                cuda_version=cuda_ver,
                device_index=self._device_index,
                compute_capability_major_minor=(0, 0),
            )
        return self._raw_device_info(torch_mod)

    def vram_snapshot_mb(self) -> VramSnapshot:
        if not self.is_available():
            return VramSnapshot(allocated_mb=0, reserved_mb=0, free_mb=0, total_mb=0)
        torch_mod = self._resolve_torch()
        assert torch_mod is not None
        allocated_bytes = int(torch_mod.cuda.memory_allocated(self._device_index))
        reserved_bytes = int(torch_mod.cuda.memory_reserved(self._device_index))
        free_bytes, total_bytes = torch_mod.cuda.mem_get_info(self._device_index)
        return VramSnapshot(
            allocated_mb=allocated_bytes // _BYTES_PER_MB,
            reserved_mb=reserved_bytes // _BYTES_PER_MB,
            free_mb=int(free_bytes) // _BYTES_PER_MB,
            total_mb=int(total_bytes) // _BYTES_PER_MB,
        )

    def synchronize(self) -> None:
        if not self.is_available():
            return None
        torch_mod = self._resolve_torch()
        if torch_mod is not None:
            torch_mod.cuda.synchronize(self._device_index)

    def empty_cache(self) -> None:
        if not self.is_available():
            return None
        torch_mod = self._resolve_torch()
        if torch_mod is not None:
            torch_mod.cuda.empty_cache()


def create_cuda_backend(
    device_index: int = 0,
    *,
    torch_module: Any | None = None,
) -> CudaBackend:
    """Resolve ``PyTorchCudaBackend`` when healthy, otherwise automatic ``CpuFallbackBackend``."""
    candidate = PyTorchCudaBackend(device_index=device_index, torch_module=torch_module)
    if candidate.is_available():
        return candidate
    reason = candidate.fallback_reason or "CUDA runtime unavailable"
    report = candidate.compatibility_report()
    if report.should_fallback_to_cpu and report.warning_reason:
        logger.warning("%s", report.warning_reason)
    return CpuFallbackBackend(fallback_reason=reason)


class VRAMOrchestrator:
    """Tier-aware VRAM lifecycle controller for RTX 5060 Ti 16GB local offloading.

    Invariants:
    1. ``TIER_A_PERCEPTION`` (~2.2GB) and ``TIER_B_STUDIO`` (~2.0GB) may coexist (~4.2GB).
    2. Entering ``TIER_C_VTON`` (~9.5GB) force-unloads all loaded ``TIER_A``/``TIER_B`` models,
       executes ``gc.collect() -> synchronize() -> empty_cache()``, and enforces
       ``free_mb >= 11_000`` (raising ``VramInsufficientError`` otherwise).
    3. Stepping down from ``TIER_C_VTON`` to ``TIER_A`` or ``TIER_B`` fully unloads ``TIER_C``
       models and flushes the CUDA cache first.
    4. Idle models auto-evict at ``60s`` (``TIER_C``), ``120s`` (``TIER_B``), ``600s`` (``TIER_A``).
    """

    def __init__(
        self,
        backend: CudaBackend | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        idle_timeouts_sec: Mapping[GPUTier, float] | None = None,
        tier_c_min_free_vram_mb: int = TIER_C_MIN_FREE_VRAM_MB,
        storage_config: StorageConfig | None = None,
    ) -> None:
        if tier_c_min_free_vram_mb < 0:
            raise ValueError(f"tier_c_min_free_vram_mb must be >= 0, got {tier_c_min_free_vram_mb}")
        if storage_config is not None:
            apply_model_cache_environment(storage_config)

        self._backend: CudaBackend = backend if backend is not None else create_cuda_backend()
        self._clock = clock
        self._tier_c_min_free_vram_mb = int(tier_c_min_free_vram_mb)

        merged_timeouts = dict(DEFAULT_IDLE_TIMEOUTS_SEC)
        if idle_timeouts_sec is not None:
            for tier_key, timeout_val in idle_timeouts_sec.items():
                if timeout_val < 0:
                    raise ValueError(f"Idle timeout for {tier_key} must be >= 0, got {timeout_val}")
                merged_timeouts[tier_key] = float(timeout_val)
        self._idle_timeouts_sec: dict[GPUTier, float] = merged_timeouts

        self._lock = threading.RLock()
        self._models: dict[str, GpuModelHandle] = {}
        self._loaded_model_ids: list[str] = []
        self._last_used_monotonic: dict[str, float] = {}
        self._current_tier: GPUTier = GPUTier.NONE

        self._monitor_stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None

    @property
    def backend(self) -> CudaBackend:
        """Return the underlying ``CudaBackend`` instance."""
        return self._backend

    @property
    def current_tier(self) -> GPUTier:
        """Return the most recently entered active ``GPUTier`` (or ``NONE``)."""
        with self._lock:
            return self._current_tier

    @property
    def active_tiers(self) -> frozenset[GPUTier]:
        """Return the set of ``GPUTier`` values that currently hold loaded models."""
        with self._lock:
            return frozenset(self._models[mid].tier for mid in self._loaded_model_ids)

    @property
    def loaded_model_ids(self) -> tuple[str, ...]:
        """Return currently loaded model IDs in load order."""
        with self._lock:
            return tuple(self._loaded_model_ids)

    @property
    def registered_model_ids(self) -> tuple[str, ...]:
        """Return all registered model IDs in registration order."""
        with self._lock:
            return tuple(self._models)

    def vram_snapshot_mb(self) -> VramSnapshot:
        """Return a thread-safe VRAM telemetry snapshot from the backend."""
        with self._lock:
            return self._backend.vram_snapshot_mb()

    def yield_to_external_gpu_if_needed(self) -> tuple[str, ...]:
        """Release resident CUDA models when a system-level workload takes priority."""
        if not isinstance(self._backend, PyTorchCudaBackend):
            return ()
        metrics = read_system_gpu_metrics()
        process_allocated_mb = current_process_gpu_allocated_mb()
        if not is_external_gpu_busy(metrics, os_allocated_mb=process_allocated_mb):
            return ()
        with self._lock:
            gpu_model_ids = tuple(
                model_id
                for model_id in self._loaded_model_ids
                if not bool(getattr(self._models[model_id], "using_cpu_fallback", False))
            )
            if not gpu_model_ids:
                return ()
            gpu_model_id_set = frozenset(gpu_model_ids)
            unloaded = self._unload_matching_models(
                lambda handle: handle.model_id in gpu_model_id_set
            )
            self._flush_cuda_memory()
            self._reconcile_current_tier()
            return unloaded

    def is_model_loaded(self, model_id: str) -> bool:
        """Return ``True`` if ``model_id`` is currently loaded on the device."""
        with self._lock:
            return model_id in self._loaded_model_ids

    def register_model(self, handle: GpuModelHandle, *, is_loaded: bool = False) -> None:
        """Register a ``GpuModelHandle`` with the orchestrator."""
        model_id = handle.model_id.strip()
        if not model_id:
            raise ValueError("GpuModelHandle.model_id must be non-empty")
        if handle.tier == GPUTier.NONE:
            raise ValueError(f"Model '{model_id}' cannot register under GPUTier.NONE")
        if handle.estimated_vram_mb < 0:
            raise ValueError(
                f"Model '{model_id}' estimated_vram_mb must be >= 0, got {handle.estimated_vram_mb}"
            )

        with self._lock:
            existing = self._models.get(model_id)
            if existing is not None and existing is not handle:
                raise ValueError(f"Model ID '{model_id}' is already registered")
            self._models[model_id] = handle
            if is_loaded and model_id not in self._loaded_model_ids:
                self._loaded_model_ids.append(model_id)
                self._last_used_monotonic[model_id] = self._clock()
                self._current_tier = handle.tier

    def unregister_model(self, model_id: str) -> None:
        """Unload (if active) and remove a registered model handle."""
        with self._lock:
            if model_id not in self._models:
                return
            if model_id in self._loaded_model_ids:
                self.unload_model(model_id, flush_cache=True)
            self._models.pop(model_id, None)

    def _flush_cuda_memory(self) -> None:
        """Execute strict ``gc.collect() -> synchronize() -> empty_cache()`` cleanup sequence."""
        gc.collect()
        self._backend.synchronize()
        self._backend.empty_cache()

    def _unload_matching_models(
        self,
        predicate: Callable[[GpuModelHandle], bool],
    ) -> tuple[str, ...]:
        """Unload all loaded models matching ``predicate`` and preserve first error if any."""
        targets = [
            mid for mid in list(self._loaded_model_ids) if predicate(self._models[mid])
        ]
        unloaded: list[str] = []
        first_error: BaseException | None = None

        for mid in targets:
            handle = self._models[mid]
            try:
                handle.unload()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
            finally:
                if mid in self._loaded_model_ids:
                    self._loaded_model_ids.remove(mid)
                self._last_used_monotonic.pop(mid, None)
                unloaded.append(mid)

        if first_error is not None:
            self._flush_cuda_memory()
            self._reconcile_current_tier()
            raise first_error

        return tuple(unloaded)

    def _reconcile_current_tier(self) -> None:
        """Re-derive ``_current_tier`` from remaining loaded models."""
        if not self._loaded_model_ids:
            self._current_tier = GPUTier.NONE
            return
        last_loaded_id = self._loaded_model_ids[-1]
        self._current_tier = self._models[last_loaded_id].tier

    def switch_tier(self, target: GPUTier, *, load_registered: bool = False) -> GPUTier:
        """Transition VRAM state to ``target`` enforcing strict tier isolation & 11GB VTON floor."""
        with self._lock:
            if target == GPUTier.NONE:
                self.unload_all()
                return self._current_tier

            if target == GPUTier.TIER_C_VTON:
                # 1. Force-unload ALL Tier A & Tier B models
                self._unload_matching_models(
                    lambda h: h.tier in _COEXISTING_LIGHT_TIERS
                )
                # 2. Mandatory cleanup order: gc.collect() -> synchronize() -> empty_cache()
                self._flush_cuda_memory()

                # 3. Verify >= 11_000 MB free before Tier C entry (unless Tier C already resident)
                tier_c_already_loaded = any(
                    self._models[mid].tier == GPUTier.TIER_C_VTON
                    for mid in self._loaded_model_ids
                )
                if not tier_c_already_loaded and self._backend.is_available():
                    snapshot = self._backend.vram_snapshot_mb()
                    if snapshot.free_mb < self._tier_c_min_free_vram_mb:
                        self._reconcile_current_tier()
                        raise VramInsufficientError(
                            target_tier=GPUTier.TIER_C_VTON,
                            required_mb=self._tier_c_min_free_vram_mb,
                            free_mb=snapshot.free_mb,
                        )

                self._current_tier = GPUTier.TIER_C_VTON
                if load_registered:
                    self._load_all_in_tier(GPUTier.TIER_C_VTON)
                else:
                    self.touch_tier(GPUTier.TIER_C_VTON)
                return self._current_tier

            # Target is TIER_A_PERCEPTION or TIER_B_STUDIO (coexisting ~4.2GB light tiers)
            tier_c_loaded = any(
                self._models[mid].tier == GPUTier.TIER_C_VTON
                for mid in self._loaded_model_ids
            )
            if tier_c_loaded or self._current_tier == GPUTier.TIER_C_VTON:
                self._unload_matching_models(lambda h: h.tier == GPUTier.TIER_C_VTON)
                self._flush_cuda_memory()

            self._current_tier = target
            if load_registered:
                self._load_all_in_tier(target)
            else:
                self.touch_tier(target)
            return self._current_tier

    def _load_all_in_tier(self, tier: GPUTier) -> None:
        now = self._clock()
        for mid, handle in self._models.items():
            if handle.tier == tier:
                if mid not in self._loaded_model_ids:
                    handle.load()
                    self._loaded_model_ids.append(mid)
                self._last_used_monotonic[mid] = now

    def load_model(self, model: str | GpuModelHandle) -> GpuModelHandle:
        """Switch to the model's tier, load weights if not resident, and mark fresh usage."""
        with self._lock:
            if isinstance(model, str):
                handle = self._models.get(model)
                if handle is None:
                    raise KeyError(f"Unregistered GPU model_id: {model!r}")
            else:
                self.register_model(model)
                handle = model

            metrics: SystemGpuMetrics | None = None
            external_busy = False
            if isinstance(self._backend, PyTorchCudaBackend):
                metrics = read_system_gpu_metrics()
                external_busy = is_external_gpu_busy(
                    metrics,
                    os_allocated_mb=current_process_gpu_allocated_mb(),
                )
            if external_busy:
                assert metrics is not None
                # An external game/rendering workload has priority. Release every NNOS
                # CUDA handle before choosing a safe CPU implementation for this task.
                self._unload_matching_models(lambda _loaded: True)
                self._flush_cuda_memory()
                cpu_loader = getattr(handle, "load_cpu_fallback", None)
                if not callable(cpu_loader):
                    self._reconcile_current_tier()
                    raise VramInsufficientError(
                        target_tier=handle.tier,
                        required_mb=handle.estimated_vram_mb,
                        free_mb=metrics.vram_free_mb,
                        detail="external GPU workload detected; CUDA model load deferred",
                    )
                cpu_loader()
                if handle.model_id not in self._loaded_model_ids:
                    self._loaded_model_ids.append(handle.model_id)
                self._last_used_monotonic[handle.model_id] = self._clock()
                self._current_tier = handle.tier
                return handle

            self.switch_tier(handle.tier)
            if handle.model_id not in self._loaded_model_ids:
                handle.load()
                self._loaded_model_ids.append(handle.model_id)
            self._last_used_monotonic[handle.model_id] = self._clock()
            self._current_tier = handle.tier
            return handle

    def unload_model(self, model_id: str, *, flush_cache: bool = True) -> bool:
        """Unload a single model by ID and optionally flush the CUDA allocator cache."""
        with self._lock:
            if model_id not in self._loaded_model_ids:
                return False
            self._unload_matching_models(lambda h: h.model_id == model_id)
            if flush_cache:
                self._flush_cuda_memory()
            self._reconcile_current_tier()
            return True

    def touch_model(self, model_id: str, *, now_monotonic: float | None = None) -> None:
        """Refresh the idle timer for a specific loaded model."""
        with self._lock:
            if model_id in self._loaded_model_ids:
                ts = self._clock() if now_monotonic is None else float(now_monotonic)
                self._last_used_monotonic[model_id] = ts

    def touch_tier(self, tier: GPUTier, *, now_monotonic: float | None = None) -> None:
        """Refresh idle timers for all currently loaded models in ``tier``."""
        if tier == GPUTier.NONE:
            return
        with self._lock:
            ts = self._clock() if now_monotonic is None else float(now_monotonic)
            for mid in self._loaded_model_ids:
                if self._models[mid].tier == tier:
                    self._last_used_monotonic[mid] = ts

    def evict_idle(self, now_monotonic: float | None = None) -> tuple[str, ...]:
        """Evict loaded models whose monotonic idle age meets or exceeds their tier timeout."""
        with self._lock:
            if not self._loaded_model_ids:
                return ()
            now = self._clock() if now_monotonic is None else float(now_monotonic)

            expired_ids: set[str] = set()
            for mid in self._loaded_model_ids:
                handle = self._models[mid]
                timeout_sec = self._idle_timeouts_sec.get(handle.tier)
                if timeout_sec is None:
                    continue
                last_used = self._last_used_monotonic.get(mid, now)
                if (now - last_used) >= timeout_sec:
                    expired_ids.add(mid)

            if not expired_ids:
                return ()

            unloaded = self._unload_matching_models(lambda h: h.model_id in expired_ids)
            self._flush_cuda_memory()
            self._reconcile_current_tier()
            return unloaded

    def unload_all(self) -> tuple[str, ...]:
        """Force-unload every loaded model across all tiers and flush CUDA allocator cache.

        Used immediately prior to Windows sleep (``SleepGuard``) and during CUDA OOM recovery.
        """
        with self._lock:
            unloaded = self._unload_matching_models(lambda _h: True)
            self._flush_cuda_memory()
            self._current_tier = GPUTier.NONE
            return unloaded

    def start_idle_monitor(
        self,
        interval_sec: float = 5.0,
        *,
        on_evict: Callable[[tuple[str, ...]], None] | None = None,
    ) -> None:
        """Start a lightweight background timer thread that periodically calls ``evict_idle``."""
        if interval_sec <= 0:
            raise ValueError(f"interval_sec must be > 0, got {interval_sec}")
        with self._lock:
            if self._monitor_thread is not None and self._monitor_thread.is_alive():
                return
            self._monitor_stop_event.clear()

            def _loop() -> None:
                while not self._monitor_stop_event.wait(timeout=interval_sec):
                    try:
                        evicted = self.evict_idle()
                        if evicted and on_evict is not None:
                            on_evict(evicted)
                    except Exception:
                        logger.exception("Unhandled error during background VRAM idle eviction")

            thread = threading.Thread(
                target=_loop,
                name="nnos-vram-idle-monitor",
                daemon=True,
            )
            self._monitor_thread = thread
            thread.start()

    def stop_idle_monitor(self, timeout_sec: float = 2.0) -> None:
        """Stop the background idle eviction timer thread if running."""
        with self._lock:
            thread = self._monitor_thread
            if thread is None:
                return
            self._monitor_stop_event.set()
            self._monitor_thread = None
        if thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=max(0.0, timeout_sec))
