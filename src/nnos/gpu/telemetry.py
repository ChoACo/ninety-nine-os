"""Low-latency system-wide NVIDIA GPU telemetry and external-load detection."""

from __future__ import annotations

import csv
import importlib
import io
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_BYTES_PER_MB = 1_048_576
_CACHE_TTL_SEC = 2.0
_NVIDIA_SMI_QUERY = (
    "nvidia-smi",
    "--query-gpu=name,utilization.gpu,memory.used,memory.total",
    "--format=csv,noheader,nounits",
)


@dataclass(frozen=True, slots=True)
class SystemGpuMetrics:
    """Point-in-time GPU utilization and memory use; memory values are MiB."""

    gpu_name: str
    util_pct: int
    vram_used_mb: int
    vram_total_mb: int
    vram_free_mb: int
    source: str


_UNAVAILABLE = SystemGpuMetrics(
    gpu_name="Unknown GPU",
    util_pct=0,
    vram_used_mb=0,
    vram_total_mb=0,
    vram_free_mb=0,
    source="unavailable",
)
_cache_lock = threading.Lock()
_cached_metrics = _UNAVAILABLE
_cached_at = 0.0
_process_cache_lock = threading.Lock()
_process_cached_mb = 0
_process_cached_at = 0.0
_nvml_available: bool | None = None
_GPU_RUNTIME_MODULES = ("torch", "onnxruntime", "paddle")


def parse_nvidia_smi_csv(output: str) -> SystemGpuMetrics:
    """Parse one ``nvidia-smi --query-gpu`` CSV record into integer MiB metrics."""
    rows = list(csv.reader(io.StringIO(output.strip())))
    if not rows or len(rows[0]) < 4:
        raise ValueError("nvidia-smi output must contain name, utilization, used, and total")
    name, util, used, total = (value.strip() for value in rows[0][:4])
    total_mb = max(0, int(total))
    used_mb = min(total_mb, max(0, int(used)))
    return SystemGpuMetrics(
        gpu_name=name or "Unknown GPU",
        util_pct=min(100, max(0, int(util))),
        vram_used_mb=used_mb,
        vram_total_mb=total_mb,
        vram_free_mb=max(0, total_mb - used_mb),
        source="nvidia-smi",
    )


def _read_nvml() -> SystemGpuMetrics | None:
    global _nvml_available
    if _nvml_available is False:
        return None
    try:
        nvml: Any = importlib.import_module("pynvml")
        _nvml_available = True
        nvml.nvmlInit()
        device = nvml.nvmlDeviceGetHandleByIndex(0)
        name_value = nvml.nvmlDeviceGetName(device)
        name = (
            name_value.decode(errors="replace")
            if isinstance(name_value, bytes)
            else str(name_value)
        )
        utilization = nvml.nvmlDeviceGetUtilizationRates(device)
        memory = nvml.nvmlDeviceGetMemoryInfo(device)
        total_mb = max(0, int(memory.total) // _BYTES_PER_MB)
        used_mb = min(total_mb, max(0, int(memory.used) // _BYTES_PER_MB))
        return SystemGpuMetrics(
            gpu_name=name,
            util_pct=min(100, max(0, int(utilization.gpu))),
            vram_used_mb=used_mb,
            vram_total_mb=total_mb,
            vram_free_mb=max(0, total_mb - used_mb),
            source="pynvml",
        )
    except ModuleNotFoundError:
        _nvml_available = False
        return None
    except Exception as exc:
        logger.debug("NVML GPU telemetry unavailable: %s", exc)
        return None


def _read_nvidia_smi() -> SystemGpuMetrics | None:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "check": True,
        "text": True,
        "timeout": 1.5,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(_NVIDIA_SMI_QUERY, **kwargs)  # noqa: S603
        return parse_nvidia_smi_csv(result.stdout)
    except Exception as exc:
        logger.debug("nvidia-smi GPU telemetry unavailable: %s", exc)
        return None


def read_system_gpu_metrics() -> SystemGpuMetrics:
    """Read system GPU utilization and VRAM, caching results for two seconds.

    NVML is preferred because it is a direct in-process driver query. If NVML is not
    installed or fails, ``nvidia-smi`` is queried with a short timeout. Failures return
    a safe, explicitly unavailable snapshot instead of interrupting GPU work or HUD refresh.
    """
    global _cached_at, _cached_metrics
    with _cache_lock:
        now = time.monotonic()
        if now - _cached_at < _CACHE_TTL_SEC:
            return _cached_metrics
        metrics = _read_nvml() or _read_nvidia_smi() or _UNAVAILABLE
        _cached_metrics = metrics
        _cached_at = time.monotonic()
        return metrics


def current_process_gpu_allocated_mb() -> int:
    """Best-effort GPU memory owned by this process, without importing torch."""
    global _process_cached_at, _process_cached_mb
    with _process_cache_lock:
        now = time.monotonic()
        if now - _process_cached_at < _CACHE_TTL_SEC:
            return _process_cached_mb
        if not any(mod in sys.modules for mod in _GPU_RUNTIME_MODULES):
            _process_cached_mb = 0
            _process_cached_at = now
            return 0
        allocated_mb = _read_current_process_nvml_mb()
        if allocated_mb is None:
            allocated_mb = _read_current_process_smi_mb()
        if allocated_mb is None:
            # Reuse an already imported torch module only; importing it can initialize
            # CUDA and allocate resources merely to inspect telemetry.
            torch = sys.modules.get("torch")
            try:
                if torch is not None and torch.cuda.is_available():
                    allocated_mb = max(
                        0,
                        int(torch.cuda.memory_reserved()) // _BYTES_PER_MB,
                    )
            except Exception as exc:
                logger.debug("Unable to read current process torch allocation: %s", exc)
        _process_cached_mb = max(0, allocated_mb or 0)
        _process_cached_at = time.monotonic()
        return _process_cached_mb


def _read_current_process_nvml_mb() -> int | None:
    global _nvml_available
    if _nvml_available is False:
        return None
    try:
        nvml: Any = importlib.import_module("pynvml")
        _nvml_available = True
        nvml.nvmlInit()
        device = nvml.nvmlDeviceGetHandleByIndex(0)
        process_id = os.getpid()
        process_queries = (
            getattr(
                nvml,
                "nvmlDeviceGetComputeRunningProcesses",
                getattr(nvml, "nvmlDeviceGetComputeRunningProcesses_v2", None),
            ),
            getattr(
                nvml,
                "nvmlDeviceGetGraphicsRunningProcesses",
                getattr(nvml, "nvmlDeviceGetGraphicsRunningProcesses_v2", None),
            ),
        )
        for get_processes in process_queries:
            if get_processes is None:
                continue
            for process in get_processes(device):
                if int(getattr(process, "pid", -1)) == process_id:
                    used = getattr(process, "usedGpuMemory", None)
                    if used is not None:
                        return max(0, int(used) // _BYTES_PER_MB)
        return 0
    except Exception as exc:
        logger.debug("Unable to read current process NVML allocation: %s", exc)
        return None


def _read_current_process_smi_mb() -> int | None:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "check": True,
        "text": True,
        "timeout": 1.5,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            (
                "nvidia-smi",
                "--query-compute-apps=pid,used_memory",
                "--format=csv,noheader,nounits",
            ),
            **kwargs,
        )
        for row in csv.reader(io.StringIO(result.stdout.strip())):
            if len(row) >= 2 and int(row[0].strip()) == os.getpid():
                return max(0, int(row[1].strip().replace("MiB", "").strip()))
        return 0
    except Exception as exc:
        logger.debug("Unable to read current process nvidia-smi allocation: %s", exc)
        return None


def is_external_gpu_busy(
    metrics: SystemGpuMetrics | None = None,
    *,
    os_allocated_mb: int = 0,
) -> bool:
    """Apply the automatic external-app/game yield thresholds to a system snapshot."""
    snapshot = metrics if metrics is not None else read_system_gpu_metrics()
    if snapshot.source == "unavailable":
        return False
    external_vram_mb = max(0, snapshot.vram_used_mb - max(0, int(os_allocated_mb)))
    return (
        (external_vram_mb >= 5_000 and snapshot.util_pct >= 25)
        or external_vram_mb >= 7_000
        or snapshot.vram_free_mb < 3_500
        or (os_allocated_mb == 0 and snapshot.util_pct >= 50)
    )


__all__ = [
    "SystemGpuMetrics",
    "current_process_gpu_allocated_mb",
    "is_external_gpu_busy",
    "parse_nvidia_smi_csv",
    "read_system_gpu_metrics",
]
