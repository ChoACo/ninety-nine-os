"""Unit tests for PR-2.1: ``VRAMOrchestrator`` & ``LocalGPUWorker`` (zero ``torch`` dependency)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from nnos.domain.enums import ChannelCode, GenderTarget, MediaRole, ShotType
from nnos.gpu import (
    CpuFallbackBackend,
    CudaBackend,
    CudaDeviceInfo,
    GpuModelHandle,
    GpuOomError,
    GPUTier,
    GPUWorkerProtocol,
    GpuWorkerShutdownError,
    LocalGPUWorker,
    LocalPerceptionResult,
    PyTorchCudaBackend,
    StudioPlugin,
    StudioRenderResult,
    StudioRenderSpec,
    VisualRAGMatch,
    VramInsufficientError,
    VRAMOrchestrator,
    VramSnapshot,
    check_blackwell_sm120_compatibility,
    create_cuda_backend,
)


@dataclass
class FakeMonotonicClock:
    """Deterministic virtual monotonic clock for testing idle eviction thresholds."""

    now: float = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class MockCudaBackend:
    """Simulates an RTX 5060 Ti 16GB CUDA caching allocator (allocated vs reserved vs free)."""

    def __init__(
        self,
        *,
        total_mb: int = 16_384,
        external_used_mb: int = 0,
        available: bool = True,
        cuda_version: str = "12.8",
        compute_capability: str = "sm_120",
        events: list[str] | None = None,
    ) -> None:
        self.total_mb = total_mb
        self.external_used_mb = external_used_mb
        self.available = available
        self.cuda_version = cuda_version
        self.compute_capability = compute_capability
        self.allocated_mb = 0
        self.cached_unallocated_mb = 0
        self.transient_leak_mb = 0
        self.events: list[str] = events if events is not None else []

    def allocate_mb(self, amount_mb: int) -> None:
        reclaimed_from_cache = min(self.cached_unallocated_mb, amount_mb)
        self.cached_unallocated_mb -= reclaimed_from_cache
        self.allocated_mb += amount_mb

    def release_to_allocator_cache_mb(self, amount_mb: int) -> None:
        released = min(self.allocated_mb, amount_mb)
        self.allocated_mb -= released
        self.cached_unallocated_mb += released

    def is_available(self) -> bool:
        return self.available

    def device_info(self) -> CudaDeviceInfo:
        return CudaDeviceInfo(
            name="NVIDIA GeForce RTX 5060 Ti",
            compute_capability=self.compute_capability,
            cuda_version=self.cuda_version,
            device_index=0,
            compute_capability_major_minor=(12, 0),
        )

    def vram_snapshot_mb(self) -> VramSnapshot:
        self.events.append("cuda:vram_snapshot_mb")
        reserved_mb = self.allocated_mb + self.cached_unallocated_mb + self.transient_leak_mb
        free_mb = max(0, self.total_mb - self.external_used_mb - reserved_mb)
        return VramSnapshot(
            allocated_mb=self.allocated_mb + self.transient_leak_mb,
            reserved_mb=reserved_mb,
            free_mb=free_mb,
            total_mb=self.total_mb,
        )

    def synchronize(self) -> None:
        self.events.append("cuda:synchronize")

    def empty_cache(self) -> None:
        self.events.append("cuda:empty_cache")
        self.cached_unallocated_mb = 0
        self.transient_leak_mb = 0


@dataclass
class MockGpuModel:
    """Mock ``GpuModelHandle`` bound to ``MockCudaBackend``."""

    _model_id: str
    _tier: GPUTier
    _estimated_vram_mb: int
    backend: MockCudaBackend
    events: list[str] = field(default_factory=list)
    loaded: bool = False
    load_count: int = 0
    unload_count: int = 0

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def tier(self) -> GPUTier:
        return self._tier

    @property
    def estimated_vram_mb(self) -> int:
        return self._estimated_vram_mb

    def load(self) -> None:
        self.events.append(f"load:{self._model_id}")
        if not self.loaded:
            self.backend.allocate_mb(self._estimated_vram_mb)
            self.loaded = True
            self.load_count += 1

    def unload(self) -> None:
        self.events.append(f"unload:{self._model_id}")
        if self.loaded:
            self.backend.release_to_allocator_cache_mb(self._estimated_vram_mb)
            self.loaded = False
            self.unload_count += 1


def test_tier_a_and_b_coexist_then_tier_c_evicts_and_flushes_in_strict_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 1: TIER_A + TIER_B coexist; TIER_C unloads A & B -> gc -> sync -> empty_cache."""
    events: list[str] = []
    # External desktop overhead = 1,500 MB:
    # With A (2,200) + B (2,000) loaded, free VRAM is 16,384 - 1,500 - 4,200 = 10,684 (< 11,000).
    # Tier C entry MUST unload A & B AND run empty_cache() BEFORE checking free_mb >= 11,000 MB!
    backend = MockCudaBackend(total_mb=16_384, external_used_mb=1_500, events=events)
    assert isinstance(backend, CudaBackend)

    real_gc_collect = __import__("gc").collect

    def tracked_gc_collect() -> int:
        events.append("gc:collect")
        return int(real_gc_collect())

    monkeypatch.setattr("nnos.gpu.vram_orchestrator.gc.collect", tracked_gc_collect)

    orchestrator = VRAMOrchestrator(backend=backend)
    siglip = MockGpuModel("siglip_so400m", GPUTier.TIER_A_PERCEPTION, 2_200, backend, events)
    birefnet = MockGpuModel("birefnet_shadow", GPUTier.TIER_B_STUDIO, 2_000, backend, events)
    catvton = MockGpuModel("catvton_flux", GPUTier.TIER_C_VTON, 9_500, backend, events)
    assert isinstance(siglip, GpuModelHandle)

    orchestrator.load_model(siglip)
    orchestrator.load_model(birefnet)

    # Tier A and Tier B coexist simultaneously (~4.2 GB)
    assert siglip.loaded is True
    assert birefnet.loaded is True
    assert orchestrator.active_tiers == frozenset(
        {GPUTier.TIER_A_PERCEPTION, GPUTier.TIER_B_STUDIO}
    )
    coexisting_snap = orchestrator.vram_snapshot_mb()
    assert coexisting_snap.allocated_mb == 4_200
    assert coexisting_snap.free_mb == 10_684  # Below 11,000 MB prior to eviction

    events.clear()

    # Transition to TIER_C_VTON by loading CatVTON
    orchestrator.load_model(catvton)

    assert siglip.loaded is False
    assert birefnet.loaded is False
    assert catvton.loaded is True
    assert orchestrator.current_tier == GPUTier.TIER_C_VTON
    assert orchestrator.loaded_model_ids == ("catvton_flux",)

    # Verify order: unload A & B -> gc.collect -> synchronize -> empty_cache -> snapshot -> load C
    assert events == [
        "unload:siglip_so400m",
        "unload:birefnet_shadow",
        "gc:collect",
        "cuda:synchronize",
        "cuda:empty_cache",
        "cuda:vram_snapshot_mb",
        "load:catvton_flux",
    ]

    # Stepping down from TIER_C_VTON to TIER_A_PERCEPTION must first unload TIER_C_VTON completely
    events.clear()
    orchestrator.load_model(siglip)
    assert catvton.loaded is False
    assert siglip.loaded is True
    assert events == [
        "unload:catvton_flux",
        "gc:collect",
        "cuda:synchronize",
        "cuda:empty_cache",
        "load:siglip_so400m",
    ]


def test_tier_c_entry_blocked_when_free_vram_below_11gb() -> None:
    """Scenario 2: Free VRAM < 11,000 MB after cleanup blocks TIER_C_VTON with VramInsufficient."""
    events: list[str] = []
    # 16,384 - 5,500 external = 10,884 MB free even when 0 NNOS models are loaded (< 11,000 MB)
    backend = MockCudaBackend(total_mb=16_384, external_used_mb=5_500, events=events)
    orchestrator = VRAMOrchestrator(backend=backend)

    siglip = MockGpuModel("siglip_so400m", GPUTier.TIER_A_PERCEPTION, 2_200, backend, events)
    catvton = MockGpuModel("catvton_flux", GPUTier.TIER_C_VTON, 9_500, backend, events)

    orchestrator.load_model(siglip)
    assert siglip.loaded is True

    with pytest.raises(VramInsufficientError) as exc_info:
        orchestrator.load_model(catvton)

    err = exc_info.value
    assert err.target_tier == GPUTier.TIER_C_VTON
    assert err.required_mb == 11_000
    assert err.free_mb == 10_884

    # Tier A was unloaded during the attempt, CatVTON was NEVER loaded, and state reverted to NONE
    assert siglip.loaded is False
    assert catvton.loaded is False
    assert catvton.load_count == 0
    assert orchestrator.current_tier == GPUTier.NONE
    assert orchestrator.loaded_model_ids == ()


def test_monotonic_idle_timeout_eviction_60s_120s_600s() -> None:
    """Scenario 3: Virtual monotonic clock verifies 60s / 120s / 600s idle auto-eviction."""
    clock = FakeMonotonicClock(now=10_000.0)
    backend = MockCudaBackend()
    orchestrator = VRAMOrchestrator(backend=backend, clock=clock)

    siglip = MockGpuModel("siglip_a", GPUTier.TIER_A_PERCEPTION, 2_200, backend)
    birefnet = MockGpuModel("birefnet_b", GPUTier.TIER_B_STUDIO, 2_000, backend)
    catvton = MockGpuModel("catvton_c", GPUTier.TIER_C_VTON, 9_500, backend)

    # Part 1: Verify TIER_C_VTON 60s idle timeout
    orchestrator.load_model(catvton)
    clock.advance(59.9)
    assert orchestrator.evict_idle() == ()
    assert catvton.loaded is True

    clock.advance(0.1)  # Exactly 60.0s elapsed
    evicted_c = orchestrator.evict_idle()
    assert evicted_c == ("catvton_c",)
    assert catvton.loaded is False
    assert orchestrator.current_tier == GPUTier.NONE
    assert orchestrator.vram_snapshot_mb().allocated_mb == 0

    # Part 2: Verify coexisting TIER_B_STUDIO (120s) and TIER_A_PERCEPTION (600s)
    orchestrator.load_model(siglip)
    orchestrator.load_model(birefnet)
    assert orchestrator.loaded_model_ids == ("siglip_a", "birefnet_b")

    clock.advance(119.9)
    assert orchestrator.evict_idle() == ()
    assert siglip.loaded is True
    assert birefnet.loaded is True

    clock.advance(0.1)  # 120.0s elapsed -> only TIER_B evicts; TIER_A stays resident
    evicted_b = orchestrator.evict_idle()
    assert evicted_b == ("birefnet_b",)
    assert birefnet.loaded is False
    assert siglip.loaded is True
    assert orchestrator.current_tier == GPUTier.TIER_A_PERCEPTION
    assert orchestrator.vram_snapshot_mb().allocated_mb == 2_200

    clock.advance(479.9)  # Total 599.9s since siglip loaded
    assert orchestrator.evict_idle() == ()
    assert siglip.loaded is True

    clock.advance(0.1)  # Total 600.0s -> TIER_A evicts
    evicted_a = orchestrator.evict_idle()
    assert evicted_a == ("siglip_a",)
    assert siglip.loaded is False
    assert orchestrator.current_tier == GPUTier.NONE
    assert orchestrator.vram_snapshot_mb().allocated_mb == 0
    assert orchestrator.vram_snapshot_mb().reserved_mb == 0


def test_background_idle_monitor_hook_invokes_eviction() -> None:
    """Verify start_idle_monitor / stop_idle_monitor background timer hook."""
    clock = FakeMonotonicClock(now=500.0)
    backend = MockCudaBackend()
    orchestrator = VRAMOrchestrator(backend=backend, clock=clock)
    catvton = MockGpuModel("catvton_c", GPUTier.TIER_C_VTON, 9_500, backend)
    orchestrator.load_model(catvton)

    evicted_events: list[tuple[str, ...]] = []
    evict_signal = threading.Event()

    def on_evict(model_ids: tuple[str, ...]) -> None:
        evicted_events.append(model_ids)
        evict_signal.set()

    orchestrator.start_idle_monitor(interval_sec=0.02, on_evict=on_evict)
    try:
        clock.advance(61.0)
        assert evict_signal.wait(timeout=1.5) is True
        assert evicted_events == [("catvton_c",)]
        assert catvton.loaded is False
    finally:
        orchestrator.stop_idle_monitor()


def test_unload_all_releases_every_tier_and_restores_zero_vram() -> None:
    """Scenario 4: SleepGuard pre-sleep unload_all() frees all models and flushes VRAM to 0 MB."""
    events: list[str] = []
    backend = MockCudaBackend(total_mb=16_384, external_used_mb=0, events=events)
    orchestrator = VRAMOrchestrator(backend=backend)

    siglip = MockGpuModel("siglip_a", GPUTier.TIER_A_PERCEPTION, 1_500, backend, events)
    ocr = MockGpuModel("paddle_ocr_a", GPUTier.TIER_A_PERCEPTION, 700, backend, events)
    birefnet = MockGpuModel("birefnet_b", GPUTier.TIER_B_STUDIO, 2_000, backend, events)

    orchestrator.load_model(siglip)
    orchestrator.load_model(ocr)
    orchestrator.load_model(birefnet)

    before = orchestrator.vram_snapshot_mb()
    assert before.allocated_mb == 4_200
    assert before.reserved_mb == 4_200
    assert before.free_mb == 12_184

    unloaded = orchestrator.unload_all()
    assert unloaded == ("siglip_a", "paddle_ocr_a", "birefnet_b")
    assert siglip.loaded is False
    assert ocr.loaded is False
    assert birefnet.loaded is False
    assert orchestrator.current_tier == GPUTier.NONE
    assert orchestrator.loaded_model_ids == ()

    after = orchestrator.vram_snapshot_mb()
    assert after.allocated_mb == 0
    assert after.reserved_mb == 0
    assert after.free_mb == 16_384


def test_local_gpu_worker_serial_execution_and_oom_auto_recovery() -> None:
    """Scenario 5: LocalGPUWorker runs strictly serially and recovers cleanly from CUDA OOM."""
    backend = MockCudaBackend(total_mb=16_384, external_used_mb=0)
    orchestrator = VRAMOrchestrator(backend=backend)
    siglip = MockGpuModel("siglip_a", GPUTier.TIER_A_PERCEPTION, 2_200, backend)
    birefnet = MockGpuModel("birefnet_b", GPUTier.TIER_B_STUDIO, 2_000, backend)

    with LocalGPUWorker(orchestrator, idle_poll_interval_sec=None) as worker:
        assert isinstance(worker, GPUWorkerProtocol)
        worker.register_model(siglip)
        worker.register_model(birefnet)

        # 1. Verify strict non-overlapping FIFO execution across concurrent caller threads
        active_in_flight = 0
        max_concurrent_observed = 0
        execution_order: list[int] = []
        worker_thread_ids: set[int] = set()
        probe_lock = threading.Lock()

        def make_job(job_idx: int) -> Callable[[], int]:
            def _job() -> int:
                nonlocal active_in_flight, max_concurrent_observed
                with probe_lock:
                    active_in_flight += 1
                    max_concurrent_observed = max(max_concurrent_observed, active_in_flight)
                    worker_thread_ids.add(threading.get_ident())
                time.sleep(0.01)
                with probe_lock:
                    execution_order.append(job_idx)
                    active_in_flight -= 1
                return job_idx * 10

            return _job

        futures = [
            worker.submit_async(GPUTier.TIER_A_PERCEPTION, make_job(i))
            for i in range(6)
        ]
        results = [fut.result(timeout=5.0) for fut in futures]

        assert results == [0, 10, 20, 30, 40, 50]
        assert execution_order == [0, 1, 2, 3, 4, 5]
        assert max_concurrent_observed == 1
        assert len(worker_thread_ids) == 1
        assert threading.get_ident() not in worker_thread_ids

        # 2. Load Tier A + Tier B models, then trigger a simulated CUDA OOM mid-inference
        worker.load_model("siglip_a")
        worker.load_model("birefnet_b")
        assert worker.vram_snapshot_mb().allocated_mb == 4_200

        def oom_job() -> None:
            backend.transient_leak_mb = 8_000
            raise RuntimeError("CUDA out of memory. Tried to allocate 6.00 GiB on GPU 0")

        with pytest.raises(GpuOomError) as oom_exc_info:
            worker.submit(GPUTier.TIER_B_STUDIO, oom_job)

        oom_err = oom_exc_info.value
        assert oom_err.failed_tier == GPUTier.TIER_B_STUDIO
        assert oom_err.unloaded_models == ("siglip_a", "birefnet_b")
        assert siglip.loaded is False
        assert birefnet.loaded is False

        # VRAM must be fully recovered to 0 MB immediately after OOM
        recovered_snap = worker.vram_snapshot_mb()
        assert recovered_snap.allocated_mb == 0
        assert recovered_snap.reserved_mb == 0
        assert recovered_snap.free_mb == 16_384
        assert worker.current_tier == GPUTier.NONE

        # 3. Worker must remain healthy and process subsequent jobs normally
        follow_up = worker.submit(
            GPUTier.TIER_A_PERCEPTION,
            lambda: (
                worker.load_model("siglip_a").model_id,
                worker.vram_snapshot_mb().allocated_mb,
            ),
        )
        assert follow_up == ("siglip_a", 2_200)

    # Exiting context manager shuts down worker and unloads remaining models
    assert siglip.loaded is False
    assert backend.vram_snapshot_mb().allocated_mb == 0

    with pytest.raises(GpuWorkerShutdownError):
        worker.submit(GPUTier.TIER_A_PERCEPTION, lambda: 1)


def test_blackwell_sm120_compatibility_and_cpu_fallback_without_torch() -> None:
    """Verify RTX 5060 Ti (sm_120) CUDA 12.8+ gate and zero-torch CpuFallbackBackend."""
    # 1. sm_120 with CUDA 12.6 -> incompatible, warns & requests CPU fallback
    incompatible_info = CudaDeviceInfo(
        name="NVIDIA GeForce RTX 5060 Ti",
        compute_capability="sm_120",
        cuda_version="12.6",
        device_index=0,
        compute_capability_major_minor=(12, 0),
    )
    bad_report = check_blackwell_sm120_compatibility(incompatible_info)
    assert bad_report.is_blackwell_sm120 is True
    assert bad_report.is_compatible is False
    assert bad_report.should_fallback_to_cpu is True
    assert bad_report.warning_reason is not None
    assert "12.8" in bad_report.warning_reason
    assert "sm_120" in bad_report.warning_reason

    # 2. Fake torch reporting sm_120 + CUDA 12.4 automatically falls back to CpuFallbackBackend
    fake_torch_cu124 = SimpleNamespace(
        version=SimpleNamespace(cuda="12.4"),
        cuda=SimpleNamespace(
            is_available=lambda: True,
            get_device_name=lambda _idx: "NVIDIA GeForce RTX 5060 Ti",
            get_device_capability=lambda _idx: (12, 0),
            memory_allocated=lambda _idx: 0,
            memory_reserved=lambda _idx: 0,
            mem_get_info=lambda _idx: (16 * 1024 * 1024 * 1024, 16 * 1024 * 1024 * 1024),
            synchronize=lambda _idx: None,
            empty_cache=lambda: None,
        ),
    )
    auto_fallback = create_cuda_backend(torch_module=fake_torch_cu124)
    assert isinstance(auto_fallback, CpuFallbackBackend)
    assert auto_fallback.is_available() is False
    assert "12.8" in auto_fallback.fallback_reason

    # 3. Fake torch module reporting sm_120 + CUDA 12.8 succeeds as PyTorchCudaBackend
    fake_torch_cu128 = SimpleNamespace(
        version=SimpleNamespace(cuda="12.8"),
        cuda=SimpleNamespace(
            is_available=lambda: True,
            get_device_name=lambda _idx: "NVIDIA GeForce RTX 5060 Ti",
            get_device_capability=lambda _idx: (12, 0),
            memory_allocated=lambda _idx: 512 * 1024 * 1024,
            memory_reserved=lambda _idx: 1024 * 1024 * 1024,
            mem_get_info=lambda _idx: (15 * 1024 * 1024 * 1024, 16 * 1024 * 1024 * 1024),
            synchronize=lambda _idx: None,
            empty_cache=lambda: None,
        ),
    )
    active_backend = create_cuda_backend(torch_module=fake_torch_cu128)
    assert isinstance(active_backend, PyTorchCudaBackend)
    assert active_backend.is_available() is True
    snap = active_backend.vram_snapshot_mb()
    assert snap.to_dict() == {
        "allocated_mb": 512,
        "reserved_mb": 1_024,
        "free_mb": 15_360,
        "total_mb": 16_384,
    }


def test_studio_plugin_and_perception_contracts_with_worker(tmp_path: Path) -> None:
    """Verify LocalPerceptionResult, VisualRAGMatch, StudioRenderSpec, and StudioPlugin."""
    rag_match = VisualRAGMatch(
        sku_id="sku_prev_001",
        similarity=0.93,
        brand="Barbour",
        category="자켓",
        size="L",
        gender_target=GenderTarget.MEN,
        final_sold_price_krw=185_000,
        sold_channel=ChannelCode.BAND,
    )
    perception = LocalPerceptionResult(
        image_path=str(tmp_path / "front.jpg"),
        shot_type=ShotType.FRONT,
        shot_confidence=0.97,
        rotation_degrees=0,
        ocr_text="BARBOUR MADE IN ENGLAND",
        ocr_confidence=0.94,
        detected_brand_hint="Barbour",
        visual_rag_matches=(rag_match,),
    )
    assert perception.visual_rag_matches[0].final_sold_price_krw == 185_000

    backend = MockCudaBackend()

    class DummyShadowPlugin:
        def __init__(self) -> None:
            self.loaded = False

        @property
        def model_id(self) -> str:
            return "birefnet_studio_v1"

        @property
        def tier(self) -> GPUTier:
            return GPUTier.TIER_B_STUDIO

        @property
        def media_role(self) -> MediaRole:
            return MediaRole.STUDIO_SHADOW

        @property
        def estimated_vram_mb(self) -> int:
            return 2_000

        def load(self) -> None:
            if not self.loaded:
                backend.allocate_mb(self.estimated_vram_mb)
                self.loaded = True

        def unload(self) -> None:
            if self.loaded:
                backend.release_to_allocator_cache_mb(self.estimated_vram_mb)
                self.loaded = False

        def render(self, spec: StudioRenderSpec) -> StudioRenderResult:
            assert self.loaded is True
            spec.output_image_path.write_bytes(b"rendered-studio-bytes")
            return StudioRenderResult(
                output_image_path=spec.output_image_path,
                output_sha256="a" * 64,
                media_role=spec.media_role,
                plugin_id=self.model_id,
                tier=self.tier,
            )

    plugin = DummyShadowPlugin()
    assert isinstance(plugin, StudioPlugin)

    src_img = tmp_path / "raw_front.jpg"
    src_img.write_bytes(b"raw-bytes")
    out_img = tmp_path / "studio_front.jpg"
    spec = StudioRenderSpec(
        sku_id="sku_001",
        source_image_path=src_img,
        output_image_path=out_img,
        media_role=MediaRole.STUDIO_SHADOW,
    )

    with LocalGPUWorker(backend=backend, idle_poll_interval_sec=None) as worker:
        render_res = worker.run_studio_plugin(plugin, spec)
        assert render_res.output_image_path == out_img
        assert out_img.read_bytes() == b"rendered-studio-bytes"
        assert worker.current_tier == GPUTier.TIER_B_STUDIO
        assert worker.vram_snapshot_mb().allocated_mb == 2_000
