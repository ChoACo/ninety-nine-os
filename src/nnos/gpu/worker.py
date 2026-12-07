"""Serial isolated ``LocalGPUWorker`` and Tier A/B/C domain-GPU contracts (Layer 1.5).

All local GPU work (SigLIP shot classification, Visual RAG vector extraction, Label OCR,
BiRefNet studio segmentation + natural shadow, and optional CatVTON virtual try-on) executes
serially on a single dedicated worker thread that exclusively owns ``VRAMOrchestrator``.

Any CUDA Out-Of-Memory failure triggers immediate ``unload_all()`` recovery on the GPU thread
and surfaces a clean ``GpuOomError`` while keeping the worker alive for subsequent jobs.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from nnos.domain.enums import GenderTarget, MediaRole, ShotType
from nnos.gpu._studio_types import (
    StudioAssetBundle,
    StudioPipelineSpec,
    StudioPlugin,
    StudioRenderResult,
    StudioRenderSpec,
    VtonRenderOutcome,
)
from nnos.gpu.label_ocr import (
    LabelOcrReading,
    LocalLabelFacts,
    PaddleLabelOcrEngine,
    extract_label_facts,
)
from nnos.gpu.shot_and_rag import SiglipShotAndRagEngine, VisualRAGMatch
from nnos.gpu.studio.shadow_compositor import StudioShadowCompositor
from nnos.gpu.studio.vton_catvton import CatVTONPlugin, build_vton_output_filename
from nnos.gpu.vram_orchestrator import (
    CudaBackend,
    GpuError,
    GpuModelHandle,
    GpuOomError,
    GPUTier,
    VRAMOrchestrator,
    VramSnapshot,
    is_cuda_oom_error,
)

logger = logging.getLogger(__name__)

_VALID_ROTATION_DEGREES: frozenset[int] = frozenset({0, 90, 180, 270})
_STUDIO_STEM_SUFFIX: str = "_studio"


class GpuWorkerShutdownError(GpuError):
    """Raised when a job is submitted to a ``LocalGPUWorker`` that has already shut down."""


# ``VisualRAGMatch`` is defined in ``shot_and_rag`` and re-exported here so existing
# PR-2.1 imports (``from nnos.gpu.worker import VisualRAGMatch``) keep working.


@dataclass(frozen=True, slots=True)
class LocalPerceptionResult:
    """Tier-A local GPU perception output (SigLIP shot classification + OCR + Visual RAG)."""

    image_path: str
    shot_type: ShotType
    shot_confidence: float
    rotation_degrees: int = 0
    ocr_text: str = ""
    ocr_confidence: float = 0.0
    detected_brand_hint: str = ""
    detected_size_hint: str = ""
    detected_material_hint: str = ""
    detected_category_hint: str = ""
    detected_gender_hint: GenderTarget | None = None
    can_skip_paid_ai_for_band: bool = False
    label_facts: LocalLabelFacts | None = None
    phash_hex: str | None = None
    embedding_model_id: str | None = None
    embedding_f16: bytes | None = None
    visual_rag_matches: tuple[VisualRAGMatch, ...] = ()

    def __post_init__(self) -> None:
        if not self.image_path.strip():
            raise ValueError("LocalPerceptionResult.image_path must be non-empty")
        if not (0.0 <= self.shot_confidence <= 1.0):
            raise ValueError(
                f"shot_confidence must be in [0.0, 1.0], got {self.shot_confidence}"
            )
        if not (0.0 <= self.ocr_confidence <= 1.0):
            raise ValueError(
                f"ocr_confidence must be in [0.0, 1.0], got {self.ocr_confidence}"
            )
        if self.rotation_degrees not in _VALID_ROTATION_DEGREES:
            raise ValueError(
                f"rotation_degrees must be one of {sorted(_VALID_ROTATION_DEGREES)}, "
                f"got {self.rotation_degrees}"
            )


@runtime_checkable
class GPUWorkerProtocol(Protocol):
    """Process/thread isolation boundary for serialized local GPU execution."""

    def submit[T](self, tier: GPUTier, fn: Callable[[], T]) -> T:
        """Execute ``fn`` serially under ``tier`` and return its result."""
        ...

    def vram_snapshot_mb(self) -> VramSnapshot:
        """Return current GPU memory telemetry in MiB."""
        ...

    def unload_all(self) -> tuple[str, ...]:
        """Force-unload all resident models and empty the CUDA cache."""
        ...

    def shutdown(self, wait: bool = True) -> None:
        """Drain queued work, release GPU resources, and terminate the isolated worker."""
        ...


@dataclass(slots=True)
class _WorkerTask:
    tier: GPUTier
    fn: Callable[[], Any]
    future: Future[Any]
    switch_before_run: bool = True


class _ShutdownSentinel:
    def __init__(self, *, unload_models: bool) -> None:
        self.unload_models = unload_models


def _coerce_image_paths(
    image_paths: Sequence[str | Path] | str | Path,
) -> tuple[str, ...]:
    if isinstance(image_paths, str | Path):
        items: Sequence[str | Path] = (image_paths,)
    else:
        items = image_paths
    paths = tuple(str(item).strip() for item in items)
    if not paths:
        raise ValueError("image_paths must contain at least one image path")
    if any(not path for path in paths):
        raise ValueError("image_paths must not contain empty paths")
    return paths


def _build_tier_b_output_path(
    output_dir: Path,
    source_path: Path,
    *,
    sku_id: str,
    used_names: set[str],
) -> Path:
    stem = source_path.stem.strip() or sku_id
    if stem.casefold().endswith(_STUDIO_STEM_SUFFIX):
        stem = stem[: -len(_STUDIO_STEM_SUFFIX)].rstrip(" _-") or sku_id
    candidate = f"{stem}.jpg"
    suffix_idx = 2
    while candidate.casefold() in used_names:
        candidate = f"{stem}_{suffix_idx}.jpg"
        suffix_idx += 1
    used_names.add(candidate.casefold())
    return output_dir / candidate


class LocalGPUWorker:
    """Single-thread FIFO GPU worker guaranteeing exclusive ``VRAMOrchestrator`` control.

    - Serializes all CUDA kernel execution, model loading/unloading, and cache flushes onto
      one dedicated daemon thread so CUDA thread-local stream state is never contended.
    - Automatically runs ``evict_idle()`` on the worker thread when idle.
    - Intercepts CUDA Out-Of-Memory failures, immediately invokes ``unload_all()`` to recover
      VRAM to a clean state, and raises ``GpuOomError`` to the caller without killing the worker.
    """

    def __init__(
        self,
        orchestrator: VRAMOrchestrator | None = None,
        *,
        backend: CudaBackend | None = None,
        idle_poll_interval_sec: float | None = 5.0,
        thread_name: str = "nnos-local-gpu-worker",
        perception_engine: SiglipShotAndRagEngine | None = None,
        label_ocr_engine: PaddleLabelOcrEngine | None = None,
        studio_compositor: StudioShadowCompositor | None = None,
        vton_plugin: CatVTONPlugin | None = None,
    ) -> None:
        if idle_poll_interval_sec is not None and idle_poll_interval_sec <= 0:
            raise ValueError(
                f"idle_poll_interval_sec must be > 0 or None, got {idle_poll_interval_sec}"
            )
        if orchestrator is not None and backend is not None:
            raise ValueError("Pass either 'orchestrator' or 'backend', not both")

        self._orchestrator = (
            orchestrator if orchestrator is not None else VRAMOrchestrator(backend=backend)
        )
        # Worker loop owns idle eviction on the GPU thread; stop any external monitor thread.
        self._orchestrator.stop_idle_monitor()

        self._perception_engine = perception_engine
        self._label_ocr_engine = label_ocr_engine
        self._ocr_unavailable_logged = False
        self._studio_compositor = studio_compositor
        self._vton_plugin = vton_plugin
        for handle in (perception_engine, label_ocr_engine, studio_compositor, vton_plugin):
            if handle is not None and handle.tier != GPUTier.NONE:
                self._orchestrator.register_model(handle)

        self._idle_poll_interval_sec = idle_poll_interval_sec
        self._queue: queue.Queue[_WorkerTask | _ShutdownSentinel] = queue.Queue()
        self._state_lock = threading.Lock()
        self._accepting = True
        self._shutdown_initiated = False

        self._thread = threading.Thread(
            target=self._worker_loop,
            name=thread_name,
            daemon=True,
        )
        self._thread.start()

    @property
    def perception_engine(self) -> SiglipShotAndRagEngine | None:
        """Return the configured Tier-A SigLIP/Visual RAG engine, if any."""
        return self._perception_engine

    @property
    def label_ocr_engine(self) -> PaddleLabelOcrEngine | None:
        """Return the configured Tier-A PaddleOCR engine, if any."""
        return self._label_ocr_engine

    @property
    def studio_compositor(self) -> StudioShadowCompositor | None:
        """Return the configured Tier-B ``StudioShadowCompositor`` plugin, if any."""
        return self._studio_compositor

    @property
    def vton_plugin(self) -> CatVTONPlugin | None:
        """Return the configured Tier-C ``CatVTONPlugin`` plugin, if any."""
        return self._vton_plugin

    def configure_perception_engines(
        self,
        *,
        perception_engine: SiglipShotAndRagEngine,
        label_ocr_engine: PaddleLabelOcrEngine | None = None,
    ) -> None:
        """Attach and register the Tier-A perception engines on the GPU worker thread.

        ``label_ocr_engine`` is optional so environments without the optional
        ``paddleocr`` runtime can keep SigLIP shot classification without
        constructing a permanently unavailable OCR handle.
        """
        self._perception_engine = perception_engine
        self._label_ocr_engine = label_ocr_engine

        def _register() -> None:
            self._orchestrator.register_model(perception_engine)
            if label_ocr_engine is not None:
                self._orchestrator.register_model(label_ocr_engine)

        if self._on_worker_thread():
            _register()
            return
        self._enqueue(GPUTier.NONE, _register, switch_before_run=False).result()

    def configure_studio_plugins(
        self,
        *,
        studio_compositor: StudioShadowCompositor | None = None,
        vton_plugin: CatVTONPlugin | None = None,
    ) -> None:
        """Attach and register Tier-B shadow and/or Tier-C VTON plugins on the GPU worker thread."""
        if studio_compositor is not None:
            self._studio_compositor = studio_compositor
        if vton_plugin is not None:
            self._vton_plugin = vton_plugin

        def _register() -> None:
            if studio_compositor is not None:
                self._orchestrator.register_model(studio_compositor)
            if vton_plugin is not None and vton_plugin.tier != GPUTier.NONE:
                self._orchestrator.register_model(vton_plugin)

        if self._on_worker_thread():
            _register()
            return
        self._enqueue(GPUTier.NONE, _register, switch_before_run=False).result()

    @property
    def is_running(self) -> bool:
        """Return ``True`` while the worker accepts tasks and the worker thread is alive."""
        with self._state_lock:
            return self._accepting and self._thread.is_alive()

    @property
    def current_tier(self) -> GPUTier:
        """Return the active ``GPUTier`` tracked by the underlying orchestrator."""
        return self._orchestrator.current_tier

    def _on_worker_thread(self) -> bool:
        return threading.current_thread() is self._thread

    def _worker_loop(self) -> None:
        while True:
            try:
                if self._idle_poll_interval_sec is None:
                    item = self._queue.get()
                else:
                    item = self._queue.get(timeout=self._idle_poll_interval_sec)
            except queue.Empty:
                try:
                    self._orchestrator.yield_to_external_gpu_if_needed()
                    self._orchestrator.evict_idle()
                except Exception:
                    logger.exception("Unhandled error during GPU worker idle monitoring")
                continue

            if isinstance(item, _ShutdownSentinel):
                try:
                    if item.unload_models:
                        self._orchestrator.unload_all()
                except Exception:
                    logger.exception("Error while unloading GPU models during worker shutdown")
                finally:
                    self._queue.task_done()
                break

            try:
                self._execute_task(item)
            finally:
                self._queue.task_done()

    def _execute_task(self, task: _WorkerTask) -> None:
        if not task.future.set_running_or_notify_cancel():
            return

        try:
            if task.switch_before_run and task.tier != GPUTier.NONE:
                self._orchestrator.switch_tier(task.tier)
            result = task.fn()
            if task.switch_before_run and task.tier != GPUTier.NONE:
                self._orchestrator.touch_tier(task.tier)
        except BaseException as exc:
            if is_cuda_oom_error(exc):
                failed_tier = (
                    task.tier
                    if task.tier != GPUTier.NONE
                    else self._orchestrator.current_tier
                )
                unloaded: tuple[str, ...] = ()
                try:
                    unloaded = self._orchestrator.unload_all()
                except Exception:
                    logger.exception("Secondary error during OOM emergency unload_all()")
                oom_err = GpuOomError(
                    f"CUDA OOM during {failed_tier.value} execution; "
                    f"emergency unload_all() freed models={list(unloaded)}: {exc}",
                    failed_tier=failed_tier,
                    unloaded_models=unloaded,
                )
                oom_err.__cause__ = exc
                task.future.set_exception(oom_err)
                return

            task.future.set_exception(exc)
            return

        task.future.set_result(result)

    def _enqueue[T](
        self,
        tier: GPUTier,
        fn: Callable[[], T],
        *,
        switch_before_run: bool = True,
    ) -> Future[T]:
        with self._state_lock:
            if not self._accepting:
                raise GpuWorkerShutdownError("LocalGPUWorker is shut down and cannot accept jobs")
            fut: Future[T] = Future()
            self._queue.put(
                _WorkerTask(
                    tier=tier,
                    fn=fn,
                    future=fut,
                    switch_before_run=switch_before_run,
                )
            )
            return fut

    def _run_on_worker[T](
        self,
        tier: GPUTier,
        fn: Callable[[], T],
        *,
        switch_before_run: bool = False,
        timeout_sec: float | None = None,
    ) -> T:
        if self._on_worker_thread():
            fut: Future[T] = Future()
            self._execute_task(
                _WorkerTask(
                    tier=tier,
                    fn=fn,
                    future=fut,
                    switch_before_run=switch_before_run,
                )
            )
            return fut.result()
        return self._enqueue(tier, fn, switch_before_run=switch_before_run).result(
            timeout=timeout_sec
        )

    def submit_async[T](self, tier: GPUTier, fn: Callable[[], T]) -> Future[T]:
        """Enqueue ``fn`` onto the serial GPU worker queue and return its ``Future``."""
        if self._on_worker_thread():
            fut: Future[T] = Future()
            self._execute_task(_WorkerTask(tier=tier, fn=fn, future=fut, switch_before_run=True))
            return fut
        return self._enqueue(tier, fn, switch_before_run=True)

    def submit[T](
        self,
        tier: GPUTier,
        fn: Callable[[], T],
        *,
        timeout_sec: float | None = None,
    ) -> T:
        """Submit ``fn`` to run serially under ``tier`` and block until completion."""
        fut = self.submit_async(tier, fn)
        return fut.result(timeout=timeout_sec)

    def submit_with_orchestrator[T](
        self,
        tier: GPUTier,
        fn: Callable[[VRAMOrchestrator], T],
        *,
        timeout_sec: float | None = None,
    ) -> T:
        """Submit a task receiving exclusive worker-thread access to ``VRAMOrchestrator``."""
        return self.submit(tier, lambda: fn(self._orchestrator), timeout_sec=timeout_sec)

    def register_model(self, handle: GpuModelHandle, *, is_loaded: bool = False) -> None:
        """Register a ``GpuModelHandle`` exclusively through the GPU worker thread."""
        if self._on_worker_thread():
            self._orchestrator.register_model(handle, is_loaded=is_loaded)
            return
        self._enqueue(
            GPUTier.NONE,
            lambda: self._orchestrator.register_model(handle, is_loaded=is_loaded),
            switch_before_run=False,
        ).result()

    def load_model(self, model: str | GpuModelHandle) -> GpuModelHandle:
        """Load a model on the dedicated GPU worker thread with full OOM protection."""
        target_tier = model.tier if not isinstance(model, str) else GPUTier.NONE
        if self._on_worker_thread():
            return self._orchestrator.load_model(model)
        return self._enqueue(
            target_tier,
            lambda: self._orchestrator.load_model(model),
            switch_before_run=False,
        ).result()

    def run_studio_plugin(
        self,
        plugin: StudioPlugin,
        spec: StudioRenderSpec,
        *,
        timeout_sec: float | None = None,
    ) -> StudioRenderResult:
        """Load ``plugin`` under its tier and execute ``plugin.render(spec)`` serially."""

        def _job() -> StudioRenderResult:
            started_ns = time.perf_counter_ns()
            self._orchestrator.load_model(plugin)
            rendered = plugin.render(spec)
            self._orchestrator.touch_model(plugin.model_id)
            if rendered.elapsed_ms > 0:
                return rendered
            elapsed_ms = max(0, (time.perf_counter_ns() - started_ns) // 1_000_000)
            return StudioRenderResult(
                output_image_path=rendered.output_image_path,
                output_sha256=rendered.output_sha256,
                media_role=rendered.media_role,
                plugin_id=rendered.plugin_id,
                tier=rendered.tier,
                elapsed_ms=elapsed_ms,
            )

        return self._run_on_worker(
            plugin.tier,
            _job,
            switch_before_run=False,
            timeout_sec=timeout_sec,
        )

    def run_virtual_tryon(
        self,
        spec: StudioRenderSpec,
        *,
        plugin: CatVTONPlugin | None = None,
        release_after_batch: bool | None = None,
        protected_paths: Sequence[Path] = (),
        timeout_sec: float | None = None,
    ) -> VtonRenderOutcome:
        """Run optional Tier-C ``CatVTONPlugin`` serially with exclusive VRAM lease & isolation."""

        def _job() -> VtonRenderOutcome:
            if not spec.enable_virtual_tryon:
                existing_paths = tuple(
                    p for p in (spec.source_image_path, *protected_paths) if p.exists()
                )
                intact = all(p.is_file() and p.stat().st_size > 0 for p in existing_paths)
                return VtonRenderOutcome(
                    succeeded=False,
                    skipped=True,
                    fallback_preserved=intact,
                )

            active_vton = plugin if plugin is not None else self._vton_plugin
            if active_vton is None:
                active_vton = CatVTONPlugin(
                    output_dir=spec.output_dir,
                    release_after_batch=(
                        spec.release_after_batch
                        if release_after_batch is None
                        else release_after_batch
                    ),
                )
                self._vton_plugin = active_vton

            return active_vton.execute_tryon(
                spec,
                orchestrator=self._orchestrator,
                release_after_batch=release_after_batch,
                protected_paths=protected_paths,
            )

        return self._run_on_worker(
            GPUTier.NONE,
            _job,
            switch_before_run=False,
            timeout_sec=timeout_sec,
        )

    def render_studio_assets(
        self,
        sku_id: str,
        front_back_paths: Sequence[str | Path] | str | Path,
        spec: StudioPipelineSpec | StudioRenderSpec,
        *,
        studio_compositor: StudioShadowCompositor | None = None,
        vton_plugin: CatVTONPlugin | None = None,
        timeout_sec: float | None = None,
    ) -> StudioAssetBundle:
        """Run Tier-B ``StudioShadowCompositor`` and optional Tier-C ``CatVTONPlugin`` for a SKU.

        Execution sequence on the dedicated GPU worker thread:
        1. Load/reuse ``StudioShadowCompositor`` (``TIER_B_STUDIO``, coexisting with ``TIER_A``)
           and render clean natural-shadow JPEGs for all ``front_back_paths``.
        2. When ``spec.enable_virtual_tryon`` is ``False``, skip ``TIER_C_VTON`` completely.
        3. When ``spec.enable_virtual_tryon`` is ``True``, acquire exclusive ``TIER_C_VTON`` lease
           (unloading Tier A & Tier B -> ``gc.collect() -> synchronize() -> empty_cache()`` ->
           ``free_mb >= 11_000`` check), generate ``vton_<stem>.jpg`` without overwriting Tier-B
           cuts, and release Tier-C VRAM in ``finally`` (``release_after_batch=True``).
        """
        normalized_sku_id = sku_id.strip()
        if not normalized_sku_id:
            raise ValueError("sku_id must be non-empty")
        coerced_paths = tuple(Path(raw) for raw in _coerce_image_paths(front_back_paths))

        if isinstance(spec, StudioPipelineSpec):
            output_dir = spec.output_dir
        else:
            output_dir = (
                spec.output_dir if spec.output_dir is not None else spec.output_image_path.parent
            )

        def _job() -> StudioAssetBundle:
            compositor = (
                studio_compositor if studio_compositor is not None else self._studio_compositor
            )
            if compositor is None:
                compositor = StudioShadowCompositor(output_dir=output_dir)
                self._studio_compositor = compositor

            self._orchestrator.load_model(compositor)
            used_names: set[str] = set()
            studio_results: list[StudioRenderResult] = []

            for source_path in coerced_paths:
                tier_b_out = _build_tier_b_output_path(
                    output_dir,
                    source_path,
                    sku_id=normalized_sku_id,
                    used_names=used_names,
                )
                tier_b_spec = StudioRenderSpec(
                    sku_id=normalized_sku_id,
                    source_image_path=source_path,
                    output_image_path=tier_b_out,
                    media_role=MediaRole.STUDIO_SHADOW,
                    canvas_width=spec.canvas_width,
                    canvas_height=spec.canvas_height,
                    background_rgb=spec.background_rgb,
                    padding_ratio=spec.padding_ratio,
                    enable_natural_shadow=spec.enable_natural_shadow,
                    shadow_opacity=spec.shadow_opacity,
                    garment_category=spec.garment_category,
                    seed=spec.seed,
                    extra_options=dict(spec.extra_options),
                )
                started_ns = time.perf_counter_ns()
                rendered = compositor.render(tier_b_spec)
                self._orchestrator.touch_model(compositor.model_id)
                if rendered.elapsed_ms <= 0:
                    elapsed_ms = max(0, (time.perf_counter_ns() - started_ns) // 1_000_000)
                    rendered = StudioRenderResult(
                        output_image_path=rendered.output_image_path,
                        output_sha256=rendered.output_sha256,
                        media_role=rendered.media_role,
                        plugin_id=rendered.plugin_id,
                        tier=rendered.tier,
                        elapsed_ms=elapsed_ms,
                    )
                studio_results.append(rendered)

            studio_tuple = tuple(studio_results)
            studio_paths = tuple(item.output_image_path for item in studio_tuple)
            protected = (*coerced_paths, *studio_paths)

            primary_front = coerced_paths[0]
            # Prefer the freshly rendered Tier-B studio cutout as the garment reference so
            # the flat-lay has a clean background; fall back to the EXIF-oriented raw front.
            vton_garment_path = studio_paths[0] if studio_paths else primary_front
            vton_out_path = output_dir / build_vton_output_filename(
                primary_front,
                fallback_stem=normalized_sku_id,
            )
            vton_spec = StudioRenderSpec(
                sku_id=normalized_sku_id,
                source_image_path=vton_garment_path,
                output_image_path=vton_out_path,
                media_role=MediaRole.STUDIO_VTON,
                canvas_width=spec.canvas_width,
                canvas_height=spec.canvas_height,
                background_rgb=spec.background_rgb,
                padding_ratio=spec.padding_ratio,
                enable_natural_shadow=spec.enable_natural_shadow,
                shadow_opacity=spec.shadow_opacity,
                garment_category=spec.garment_category,
                person_reference_path=spec.person_reference_path,
                seed=spec.seed,
                extra_options=dict(spec.extra_options),
                enable_virtual_tryon=spec.enable_virtual_tryon,
                model_template_id=spec.model_template_id,
                garment_part=spec.garment_part,
                release_after_batch=spec.release_after_batch,
                output_dir=output_dir,
            )

            active_vton = vton_plugin if vton_plugin is not None else self._vton_plugin
            if not spec.enable_virtual_tryon:
                if active_vton is not None:
                    vton_outcome = active_vton.execute_tryon(
                        vton_spec,
                        orchestrator=self._orchestrator,
                        release_after_batch=spec.release_after_batch,
                        protected_paths=protected,
                    )
                else:
                    intact = all(p.is_file() and p.stat().st_size > 0 for p in protected)
                    vton_outcome = VtonRenderOutcome(
                        succeeded=False,
                        skipped=True,
                        fallback_preserved=intact,
                    )
                return StudioAssetBundle(
                    sku_id=normalized_sku_id,
                    studio_results=studio_tuple,
                    vton_outcome=vton_outcome,
                )

            if active_vton is None:
                active_vton = CatVTONPlugin(
                    output_dir=output_dir,
                    release_after_batch=spec.release_after_batch,
                )
                self._vton_plugin = active_vton

            vton_outcome = active_vton.execute_tryon(
                vton_spec,
                orchestrator=self._orchestrator,
                release_after_batch=spec.release_after_batch,
                protected_paths=protected,
            )
            return StudioAssetBundle(
                sku_id=normalized_sku_id,
                studio_results=studio_tuple,
                vton_outcome=vton_outcome,
            )

        return self._run_on_worker(
            GPUTier.NONE,
            _job,
            switch_before_run=False,
            timeout_sec=timeout_sec,
        )

    def _warn_ocr_unavailable_once(self, reason: str) -> None:
        if self._ocr_unavailable_logged:
            return
        self._ocr_unavailable_logged = True
        logger.warning(
            "PaddleOCR unavailable; continuing with SigLIP shot classification and "
            "embeddings only (OCR text will be empty): %s",
            reason,
        )

    def perceive_product(
        self,
        image_paths: Sequence[str | Path] | str | Path,
        *,
        top_k: int = 3,
        min_similarity: float = 0.80,
        timeout_sec: float | None = None,
    ) -> tuple[LocalPerceptionResult, ...]:
        """Run the complete Tier-A perception pipeline for one product.

        Pipeline per product: SigLIP shot classification -> PaddleOCR for ``TAG`` and
        ``CARE_LABEL`` shots -> front-image float16 embedding -> Visual RAG retrieval of
        historical sold SKUs -> :class:`LocalPerceptionResult` per input image.

        When the optional ``paddleocr`` runtime is absent, SigLIP classification and
        embeddings still complete and OCR fields remain empty.
        """

        paths = _coerce_image_paths(image_paths)
        perception_engine = self._perception_engine
        label_ocr_engine = self._label_ocr_engine
        if perception_engine is None:
            raise GpuError("perceive_product requires a configured 'perception_engine'")

        def _job() -> tuple[LocalPerceptionResult, ...]:
            self._orchestrator.load_model(perception_engine)

            ocr_engine = label_ocr_engine
            if ocr_engine is None:
                self._warn_ocr_unavailable_once("label OCR engine is not configured")
            elif not ocr_engine.is_available():
                self._warn_ocr_unavailable_once("paddleocr package is not installed")
                ocr_engine = None
            else:
                try:
                    self._orchestrator.load_model(ocr_engine)
                except GpuError as exc:
                    self._warn_ocr_unavailable_once(str(exc))
                    ocr_engine = None

            classifications: list[tuple[str, ShotType, float]] = []
            for path in paths:
                shot_type, confidence = perception_engine.classify_shot(path)
                classifications.append((path, shot_type, confidence))

            ocr_readings: dict[int, LabelOcrReading] = {}
            if ocr_engine is not None:
                for index, (_path, shot_type, _confidence) in enumerate(classifications):
                    if shot_type not in {ShotType.TAG, ShotType.CARE_LABEL}:
                        continue
                    try:
                        ocr_readings[index] = ocr_engine.read_label(_path)
                    except GpuError as exc:
                        self._warn_ocr_unavailable_once(str(exc))
                        ocr_engine = None
                        break

            front_index = next(
                (
                    index
                    for index, (_path, shot_type, _confidence) in enumerate(classifications)
                    if shot_type == ShotType.FRONT
                ),
                None,
            )
            front_embedding: bytes | None = None
            visual_rag_matches: list[VisualRAGMatch] = []
            if front_index is not None:
                front_embedding = perception_engine.embed_image(classifications[front_index][0])
                if perception_engine.has_visual_rag:
                    visual_rag_matches = perception_engine.search_visual_rag(
                        front_embedding,
                        top_k=top_k,
                        min_similarity=min_similarity,
                    )

            tag_first_indices = sorted(
                ocr_readings,
                key=lambda index: (
                    0 if classifications[index][1] == ShotType.TAG else 1,
                    0 if classifications[index][1] == ShotType.CARE_LABEL else 1,
                    index,
                ),
            )
            all_ocr_texts = tuple(
                text
                for index in tag_first_indices
                for text in ocr_readings[index].texts
            )
            product_facts = extract_label_facts(
                all_ocr_texts,
                rag_matches=visual_rag_matches,
            )
            rag_tuple = tuple(visual_rag_matches)

            results: list[LocalPerceptionResult] = []
            for index, (path, shot_type, confidence) in enumerate(classifications):
                reading = ocr_readings.get(index)
                is_front = index == front_index
                results.append(
                    LocalPerceptionResult(
                        image_path=path,
                        shot_type=shot_type,
                        shot_confidence=confidence,
                        ocr_text=reading.combined_text if reading is not None else "",
                        ocr_confidence=reading.confidence if reading is not None else 0.0,
                        detected_brand_hint=product_facts.brand,
                        detected_size_hint=product_facts.size,
                        detected_material_hint=product_facts.material,
                        detected_category_hint=product_facts.category,
                        detected_gender_hint=product_facts.gender_target,
                        can_skip_paid_ai_for_band=product_facts.can_skip_paid_ai_for_band,
                        label_facts=product_facts,
                        embedding_model_id=(
                            perception_engine.model_id if is_front else None
                        ),
                        embedding_f16=front_embedding if is_front else None,
                        visual_rag_matches=rag_tuple if is_front else (),
                    )
                )
            return tuple(results)

        return self.submit(GPUTier.TIER_A_PERCEPTION, _job, timeout_sec=timeout_sec)

    def classify_shots(
        self,
        image_paths: Sequence[str | Path],
        *,
        timeout_sec: float | None = None,
    ) -> tuple[tuple[str, ShotType, float], ...]:
        """Batch classify folder photos locally without running OCR or visual RAG."""
        paths = _coerce_image_paths(image_paths)
        perception_engine = self._perception_engine
        if perception_engine is None:
            raise GpuError("classify_shots requires a configured SigLIP perception engine")

        def _job() -> tuple[tuple[str, ShotType, float], ...]:
            self._orchestrator.load_model(perception_engine)
            classified: list[tuple[str, ShotType, float]] = []
            for path in paths:
                shot_type, confidence = perception_engine.classify_shot(path)
                classified.append((path, shot_type, confidence))
            return tuple(classified)

        return self.submit(GPUTier.TIER_A_PERCEPTION, _job, timeout_sec=timeout_sec)

    def perceive_image(
        self,
        image_path: str | Path,
        *,
        top_k: int = 3,
        min_similarity: float = 0.80,
        timeout_sec: float | None = None,
    ) -> LocalPerceptionResult:
        """Convenience wrapper around :meth:`perceive_product` for a single image."""

        return self.perceive_product(
            [image_path],
            top_k=top_k,
            min_similarity=min_similarity,
            timeout_sec=timeout_sec,
        )[0]

    def evict_idle(self, now_monotonic: float | None = None) -> tuple[str, ...]:
        """Trigger monotonic idle eviction serialized on the GPU worker thread."""
        if self._on_worker_thread():
            return self._orchestrator.evict_idle(now_monotonic=now_monotonic)
        return self._enqueue(
            GPUTier.NONE,
            lambda: self._orchestrator.evict_idle(now_monotonic=now_monotonic),
            switch_before_run=False,
        ).result()

    def vram_snapshot_mb(self) -> VramSnapshot:
        """Query VRAM telemetry serialized through the GPU worker thread."""
        if self._on_worker_thread():
            return self._orchestrator.vram_snapshot_mb()
        with self._state_lock:
            if not self._accepting:
                return self._orchestrator.vram_snapshot_mb()
            fut: Future[VramSnapshot] = Future()
            self._queue.put(
                _WorkerTask(
                    tier=GPUTier.NONE,
                    fn=self._orchestrator.vram_snapshot_mb,
                    future=fut,
                    switch_before_run=False,
                )
            )
        return fut.result()

    def unload_all(self) -> tuple[str, ...]:
        """Force-unload all models and empty CUDA cache on the GPU worker thread."""
        if self._on_worker_thread():
            return self._orchestrator.unload_all()
        with self._state_lock:
            if not self._accepting:
                if self._thread.is_alive():
                    self._thread.join()
                return self._orchestrator.unload_all()
            fut: Future[tuple[str, ...]] = Future()
            self._queue.put(
                _WorkerTask(
                    tier=GPUTier.NONE,
                    fn=self._orchestrator.unload_all,
                    future=fut,
                    switch_before_run=False,
                )
            )
        return fut.result()

    def shutdown(self, wait: bool = True, *, unload_models: bool = True) -> None:
        """Stop accepting jobs, drain pending tasks, unload models, and join worker thread."""
        with self._state_lock:
            self._accepting = False
            if not self._shutdown_initiated:
                self._shutdown_initiated = True
                self._queue.put(_ShutdownSentinel(unload_models=unload_models))

        if wait and self._thread.is_alive() and not self._on_worker_thread():
            self._thread.join()

    def __enter__(self) -> LocalGPUWorker:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.shutdown(wait=True, unload_models=True)


__all__ = [
    "GPUWorkerProtocol",
    "GpuWorkerShutdownError",
    "LocalGPUWorker",
    "LocalPerceptionResult",
    "StudioAssetBundle",
    "StudioPipelineSpec",
    "StudioPlugin",
    "StudioRenderResult",
    "StudioRenderSpec",
    "VisualRAGMatch",
    "VtonRenderOutcome",
    "is_cuda_oom_error",
]
