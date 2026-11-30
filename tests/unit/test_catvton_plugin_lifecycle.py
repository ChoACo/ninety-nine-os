"""Unit tests for PR-2.4 Tier-C optional CatVTON plugin, template registry, and studio pipeline."""

from __future__ import annotations

import gc
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageDraw

import nnos.gpu.studio.vton_catvton as catvton_module
from nnos.domain.enums import GenderTarget, MediaRole
from nnos.gpu import (
    CATVTON_ESTIMATED_VRAM_MB,
    CATVTON_PLUGIN_ID,
    CatVTONPlugin,
    CudaDeviceInfo,
    GarmentPart,
    GpuModelHandle,
    GPUTier,
    LazyCatVtonBackend,
    LocalGPUWorker,
    ModelTemplateError,
    ModelTemplateNotFoundError,
    ModelTemplateRegistry,
    StudioPipelineSpec,
    StudioPlugin,
    StudioRenderSpec,
    StudioShadowCompositor,
    VRAMOrchestrator,
    VramSnapshot,
    VtonBackend,
    compute_sha256,
    infer_garment_part,
    normalize_garment_part,
)


class TrackedCudaBackend:
    """Deterministic 16GB RTX 5060 Ti simulator tracking every allocator and sync call."""

    def __init__(
        self,
        *,
        total_mb: int = 16_384,
        external_used_mb: int = 0,
        events: list[str] | None = None,
    ) -> None:
        self.total_mb = total_mb
        self.external_used_mb = external_used_mb
        self.allocated_mb = 0
        self.cached_unallocated_mb = 0
        self.transient_leak_mb = 0
        self.events: list[str] = events if events is not None else []

    def allocate_mb(self, amount_mb: int) -> None:
        reclaimed = min(self.cached_unallocated_mb, amount_mb)
        self.cached_unallocated_mb -= reclaimed
        self.allocated_mb += amount_mb

    def release_to_cache_mb(self, amount_mb: int) -> None:
        released = min(self.allocated_mb, amount_mb)
        self.allocated_mb -= released
        self.cached_unallocated_mb += released

    def is_available(self) -> bool:
        return True

    def device_info(self) -> CudaDeviceInfo:
        return CudaDeviceInfo(
            name="NVIDIA GeForce RTX 5060 Ti",
            compute_capability="sm_120",
            cuda_version="12.8",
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
class TrackedTierAModel:
    """Fake Tier-A perception/OCR model occupying VRAM on ``TrackedCudaBackend``."""

    _model_id: str
    _vram_mb: int
    cuda: TrackedCudaBackend
    events: list[str]
    loaded: bool = False

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def tier(self) -> GPUTier:
        return GPUTier.TIER_A_PERCEPTION

    @property
    def estimated_vram_mb(self) -> int:
        return self._vram_mb

    def load(self) -> None:
        self.events.append(f"load:{self._model_id}")
        if not self.loaded:
            self.cuda.allocate_mb(self._vram_mb)
            self.loaded = True

    def unload(self) -> None:
        self.events.append(f"unload:{self._model_id}")
        if self.loaded:
            self.cuda.release_to_cache_mb(self._vram_mb)
            self.loaded = False


@dataclass
class TrackedSegmentationBackend:
    """Deterministic Tier-B BiRefNet backend tied to ``TrackedCudaBackend``."""

    cuda: TrackedCudaBackend
    events: list[str]
    vram_mb: int = 2_000
    loaded: bool = False
    load_count: int = 0
    unload_count: int = 0
    segment_count: int = 0

    def load(self) -> None:
        self.events.append("load:studio_shadow_v2")
        self.load_count += 1
        if not self.loaded:
            self.cuda.allocate_mb(self.vram_mb)
            self.loaded = True

    def unload(self) -> None:
        self.events.append("unload:studio_shadow_v2")
        self.unload_count += 1
        if self.loaded:
            self.cuda.release_to_cache_mb(self.vram_mb)
            self.loaded = False

    def segment_rgba(self, image: Image.Image) -> Image.Image:
        self.events.append("render:studio_shadow_v2")
        self.segment_count += 1
        rgba = Image.new("RGBA", image.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(rgba)
        w, h = image.size
        draw.rounded_rectangle(
            (w // 5, h // 6, w - w // 5, h - h // 6),
            radius=32,
            fill=(44, 82, 138, 255),
        )
        return rgba


@dataclass
class TrackedVtonBackend:
    """Deterministic Tier-C CatVTON backend tied to ``TrackedCudaBackend``."""

    cuda: TrackedCudaBackend
    events: list[str]
    vram_mb: int = CATVTON_ESTIMATED_VRAM_MB
    oom_on_load: bool = False
    oom_on_tryon: bool = False
    fail_on_tryon: Exception | None = None
    loaded: bool = False
    load_count: int = 0
    unload_count: int = 0
    tryon_count: int = 0
    seen_calls: list[tuple[tuple[int, int], Path, str]] = field(default_factory=list)

    def load(self) -> None:
        self.events.append("load:vton_catvton")
        self.load_count += 1
        if self.oom_on_load:
            self.cuda.transient_leak_mb = 5_000
            raise RuntimeError("CUDA out of memory while loading CatVTON BF16 UNet weights")
        if not self.loaded:
            self.cuda.allocate_mb(self.vram_mb)
            self.loaded = True

    def unload(self) -> None:
        self.events.append("unload:vton_catvton")
        self.unload_count += 1
        if self.loaded:
            self.cuda.release_to_cache_mb(self.vram_mb)
            self.loaded = False

    def generate_tryon(
        self,
        garment_image: Image.Image,
        model_template_path: Path,
        garment_part: str,
    ) -> Image.Image:
        self.events.append("tryon:vton_catvton")
        self.tryon_count += 1
        self.seen_calls.append((garment_image.size, model_template_path, garment_part))

        if self.oom_on_tryon:
            self.cuda.transient_leak_mb = 4_500
            raise RuntimeError("CUDA out of memory. Tried to allocate 3.50 GiB on GPU 0")
        if self.fail_on_tryon is not None:
            raise self.fail_on_tryon

        with Image.open(model_template_path) as person:
            canvas = person.convert("RGB").copy()
        draw = ImageDraw.Draw(canvas)
        w, h = canvas.size
        draw.rectangle((w // 4, h // 4, w - w // 4, h // 2), fill=(35, 95, 165))
        return canvas


def _write_raw_garment(path: Path, color: tuple[int, int, int] = (180, 190, 205)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (900, 900), color)
    draw = ImageDraw.Draw(img)
    draw.rectangle((220, 180, 680, 720), fill=(48, 76, 126))
    img.save(path, format="JPEG", quality=92)


def test_render_studio_assets_enforces_strict_tier_ab_unload_empty_cache_tier_c_load_tryon_unload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With Tier A + Tier B resident, VTON evicts A/B -> flushes -> runs C -> unloads C."""
    events: list[str] = []
    # External overhead = 1,500 MB:
    # With Tier A (2,200) + Tier B (2,000), free_mb = 16,384 - 1,500 - 4,200 = 10,684 (< 11,000).
    # Tier C entry ONLY succeeds if Tier A & Tier B are unloaded AND empty_cache() runs first!
    cuda = TrackedCudaBackend(total_mb=16_384, external_used_mb=1_500, events=events)

    real_gc_collect = gc.collect

    def tracked_gc() -> int:
        events.append("gc:collect")
        return int(real_gc_collect())

    monkeypatch.setattr("nnos.gpu.vram_orchestrator.gc.collect", tracked_gc)

    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "studio_out"
    raw_front = raw_dir / "front.jpg"
    raw_back = raw_dir / "back.jpg"
    _write_raw_garment(raw_front, (182, 188, 195))
    _write_raw_garment(raw_back, (176, 182, 190))

    templates = ModelTemplateRegistry.seed_minimal_templates(tmp_path / "templates")
    siglip = TrackedTierAModel("siglip_so400m", 1_500, cuda, events)
    paddle_ocr = TrackedTierAModel("paddle_ocr", 700, cuda, events)
    seg_backend = TrackedSegmentationBackend(cuda=cuda, events=events)
    compositor = StudioShadowCompositor(segmenter=seg_backend, output_dir=out_dir)
    vton_backend = TrackedVtonBackend(cuda=cuda, events=events)
    vton_plugin = CatVTONPlugin(
        backend=vton_backend,
        template_registry=templates,
        output_dir=out_dir,
        release_after_batch=True,
    )

    assert isinstance(vton_plugin, StudioPlugin)
    assert isinstance(vton_plugin, GpuModelHandle)
    assert isinstance(vton_backend, VtonBackend)
    assert vton_plugin.plugin_id == CATVTON_PLUGIN_ID == "vton_catvton"
    assert vton_plugin.required_tier == GPUTier.TIER_C_VTON
    assert vton_plugin.tier == GPUTier.TIER_C_VTON
    assert vton_plugin.estimated_vram_mb == 9_500
    assert vton_plugin.media_role == MediaRole.STUDIO_VTON

    orchestrator = VRAMOrchestrator(backend=cuda)
    with LocalGPUWorker(
        orchestrator,
        idle_poll_interval_sec=None,
        studio_compositor=compositor,
        vton_plugin=vton_plugin,
    ) as worker:
        # Pre-load Tier A + Tier B so both coexist in VRAM (4,200 MB total)
        worker.load_model(siglip)
        worker.load_model(paddle_ocr)
        worker.load_model(compositor)
        assert siglip.loaded is True
        assert paddle_ocr.loaded is True
        assert compositor.is_loaded is True
        assert worker.vram_snapshot_mb().allocated_mb == 4_200

        events.clear()

        spec = StudioPipelineSpec(
            output_dir=out_dir,
            enable_virtual_tryon=True,
            model_template_id="mens_minimal_01",
            garment_part="upper",
            release_after_batch=True,
        )
        bundle = worker.render_studio_assets("sku_vton_001", [raw_front, raw_back], spec)

        # Verify exact lifecycle sequence:
        # Tier B renders -> Tier A/B unload -> gc/sync/empty_cache -> 11GB check ->
        # Tier C load -> try-on generation -> Tier C unload -> gc/sync/empty_cache
        assert events == [
            "render:studio_shadow_v2",
            "render:studio_shadow_v2",
            "unload:siglip_so400m",
            "unload:paddle_ocr",
            "unload:studio_shadow_v2",
            "gc:collect",
            "cuda:synchronize",
            "cuda:empty_cache",
            "cuda:vram_snapshot_mb",
            "load:vton_catvton",
            "tryon:vton_catvton",
            "unload:vton_catvton",
            "gc:collect",
            "cuda:synchronize",
            "cuda:empty_cache",
        ]

        # Tier B studio files AND separate vton_<stem>.jpg both exist without collision
        assert bundle.studio_image_paths == (out_dir / "front.jpg", out_dir / "back.jpg")
        assert (out_dir / "front.jpg").is_file()
        assert (out_dir / "back.jpg").is_file()
        assert bundle.vton_outcome.succeeded is True
        assert bundle.vton_outcome.skipped is False
        assert bundle.vton_outcome.fallback_preserved is True
        assert bundle.vton_outcome.vram_released is True
        assert bundle.vton_image_path == out_dir / "vton_front.jpg"
        assert (out_dir / "vton_front.jpg").is_file()
        assert compute_sha256(out_dir / "front.jpg") != compute_sha256(out_dir / "vton_front.jpg")
        assert bundle.all_output_paths == (
            out_dir / "front.jpg",
            out_dir / "back.jpg",
            out_dir / "vton_front.jpg",
        )

        # After release_after_batch=True, all NNOS VRAM is back at 0 MB
        after_snap = worker.vram_snapshot_mb()
        assert after_snap.allocated_mb == 0
        assert after_snap.reserved_mb == 0
        assert worker.current_tier == GPUTier.NONE
        assert vton_plugin.is_loaded is False


def test_vram_insufficient_error_preserves_tier_b_studio_cuts_and_restores_zero_vram(
    tmp_path: Path,
) -> None:
    """When < 11GB free VRAM blocks Tier C, Tier B studio cuts stay intact and NNOS VRAM is 0 MB."""
    events: list[str] = []
    # External usage = 6,000 MB -> max free is 10,384 MB (< 11,000 MB required for Tier C)
    cuda = TrackedCudaBackend(total_mb=16_384, external_used_mb=6_000, events=events)

    raw_front = tmp_path / "raw" / "jacket_front.jpg"
    raw_back = tmp_path / "raw" / "jacket_back.jpg"
    _write_raw_garment(raw_front)
    _write_raw_garment(raw_back)
    out_dir = tmp_path / "studio_out"

    templates = ModelTemplateRegistry.seed_minimal_templates(tmp_path / "templates")
    siglip = TrackedTierAModel("siglip_so400m", 1_500, cuda, events)
    seg_backend = TrackedSegmentationBackend(cuda=cuda, events=events)
    compositor = StudioShadowCompositor(segmenter=seg_backend, output_dir=out_dir)
    vton_backend = TrackedVtonBackend(cuda=cuda, events=events)
    vton_plugin = CatVTONPlugin(
        backend=vton_backend,
        template_registry=templates,
        output_dir=out_dir,
    )

    orchestrator = VRAMOrchestrator(backend=cuda)
    with LocalGPUWorker(
        orchestrator,
        idle_poll_interval_sec=None,
        studio_compositor=compositor,
        vton_plugin=vton_plugin,
    ) as worker:
        worker.load_model(siglip)
        spec = StudioPipelineSpec(
            output_dir=out_dir,
            enable_virtual_tryon=True,
            model_template_id="mens_minimal_01",
        )
        bundle = worker.render_studio_assets("sku_low_vram", [raw_front, raw_back], spec)

        # Tier B studio renders succeeded and remain intact on disk
        assert len(bundle.studio_results) == 2
        for studio_res in bundle.studio_results:
            assert studio_res.output_image_path.is_file()
            assert studio_res.output_sha256 == compute_sha256(studio_res.output_image_path)

        # Tier C failed pre-flight cleanly without loading weights or writing vton_*.jpg
        outcome = bundle.vton_outcome
        assert outcome.succeeded is False
        assert outcome.skipped is False
        assert outcome.fallback_preserved is True
        assert outcome.vram_released is True
        assert outcome.error_type == "VramInsufficientError"
        assert outcome.error_detail is not None
        assert "11000" in outcome.error_detail
        assert vton_backend.load_count == 0
        assert vton_backend.tryon_count == 0
        assert not (out_dir / "vton_jacket_front.jpg").exists()

        snap = worker.vram_snapshot_mb()
        assert snap.allocated_mb == 0
        assert snap.reserved_mb == 0
        assert worker.current_tier == GPUTier.NONE


@pytest.mark.parametrize("oom_phase", ["tryon", "load"])
def test_cuda_oom_during_tier_c_preserves_tier_b_cuts_and_recovers_zero_vram(
    tmp_path: Path,
    oom_phase: str,
) -> None:
    """CUDA OOM in CatVTON load()/generate_tryon() preserves Tier B files and restores 0 MB VRAM."""
    events: list[str] = []
    cuda = TrackedCudaBackend(total_mb=16_384, external_used_mb=0, events=events)

    raw_front = tmp_path / "raw" / "coat_front.jpg"
    raw_back = tmp_path / "raw" / "coat_back.jpg"
    _write_raw_garment(raw_front)
    _write_raw_garment(raw_back)
    out_dir = tmp_path / "studio_out"

    templates = ModelTemplateRegistry.seed_minimal_templates(tmp_path / "templates")
    siglip = TrackedTierAModel("siglip_so400m", 2_200, cuda, events)
    seg_backend = TrackedSegmentationBackend(cuda=cuda, events=events)
    compositor = StudioShadowCompositor(segmenter=seg_backend, output_dir=out_dir)
    vton_backend = TrackedVtonBackend(
        cuda=cuda,
        events=events,
        oom_on_load=(oom_phase == "load"),
        oom_on_tryon=(oom_phase == "tryon"),
    )
    vton_plugin = CatVTONPlugin(
        backend=vton_backend,
        template_registry=templates,
        output_dir=out_dir,
    )

    orchestrator = VRAMOrchestrator(backend=cuda)
    with LocalGPUWorker(
        orchestrator,
        idle_poll_interval_sec=None,
        studio_compositor=compositor,
        vton_plugin=vton_plugin,
    ) as worker:
        worker.load_model(siglip)
        spec = StudioPipelineSpec(
            output_dir=out_dir,
            enable_virtual_tryon=True,
            model_template_id="womens_minimal_01",
            garment_part="overall",
        )
        bundle = worker.render_studio_assets("sku_oom_001", [raw_front, raw_back], spec)

        # Tier B studio files are 100% preserved and readable
        front_studio = out_dir / "coat_front.jpg"
        back_studio = out_dir / "coat_back.jpg"
        assert front_studio.is_file()
        assert back_studio.is_file()
        with Image.open(front_studio) as opened:
            assert opened.size == (1_200, 1_200)

        # OOM isolated into VtonRenderOutcome; no partial temp files or vton_*.jpg left behind
        outcome = bundle.vton_outcome
        assert outcome.succeeded is False
        assert outcome.skipped is False
        assert outcome.fallback_preserved is True
        assert outcome.vram_released is True
        assert outcome.error_detail is not None
        assert "out of memory" in outcome.error_detail.casefold()
        assert list(out_dir.glob("*.tmp.jpg")) == []
        assert not (out_dir / "vton_coat_front.jpg").exists()

        # VRAM recovered to 0 MB (including transient_leak_mb flushed via empty_cache)
        snap = worker.vram_snapshot_mb()
        assert snap.allocated_mb == 0
        assert snap.reserved_mb == 0
        assert snap.free_mb == 16_384
        assert worker.current_tier == GPUTier.NONE
        assert vton_plugin.is_loaded is False

        # Worker stays alive and healthy for subsequent Tier A tasks
        worker.load_model(siglip)
        assert worker.vram_snapshot_mb().allocated_mb == 2_200


def test_enable_virtual_tryon_false_never_loads_tier_c_and_keeps_tier_ab_resident(
    tmp_path: Path,
) -> None:
    """When enable_virtual_tryon=False, Tier C is never touched and Tier A/B stay loaded."""
    events: list[str] = []
    cuda = TrackedCudaBackend(total_mb=16_384, external_used_mb=0, events=events)

    raw_front = tmp_path / "raw" / "knit_front.jpg"
    _write_raw_garment(raw_front)
    out_dir = tmp_path / "studio_out"

    siglip = TrackedTierAModel("siglip_so400m", 1_500, cuda, events)
    seg_backend = TrackedSegmentationBackend(cuda=cuda, events=events)
    compositor = StudioShadowCompositor(segmenter=seg_backend, output_dir=out_dir)
    vton_backend = TrackedVtonBackend(cuda=cuda, events=events)
    vton_plugin = CatVTONPlugin(backend=vton_backend, output_dir=out_dir)

    orchestrator = VRAMOrchestrator(backend=cuda)
    with LocalGPUWorker(
        orchestrator,
        idle_poll_interval_sec=None,
        studio_compositor=compositor,
        vton_plugin=vton_plugin,
    ) as worker:
        worker.load_model(siglip)
        events.clear()

        spec = StudioPipelineSpec(
            output_dir=out_dir,
            enable_virtual_tryon=False,
        )
        bundle = worker.render_studio_assets("sku_no_vton", [raw_front], spec)

        assert (out_dir / "knit_front.jpg").is_file()
        assert bundle.vton_outcome.succeeded is False
        assert bundle.vton_outcome.skipped is True
        assert bundle.vton_outcome.fallback_preserved is True
        assert bundle.vton_image_path is None
        assert vton_backend.load_count == 0
        assert vton_backend.unload_count == 0
        assert vton_backend.tryon_count == 0
        assert not (out_dir / "vton_knit_front.jpg").exists()

        # Coexisting Tier A (1,500 MB) + Tier B (2,000 MB) remain resident without eviction
        assert siglip.loaded is True
        assert compositor.is_loaded is True
        assert worker.vram_snapshot_mb().allocated_mb == 3_500
        assert "load:vton_catvton" not in events


def test_catvton_never_overwrites_tier_b_cut_and_supports_release_after_batch_toggle(
    tmp_path: Path,
) -> None:
    """Even if output_image_path matches Tier B's filename, CatVTON writes vton_<stem>.jpg."""
    events: list[str] = []
    cuda = TrackedCudaBackend(events=events)
    templates = ModelTemplateRegistry.seed_minimal_templates(tmp_path / "templates")

    raw_front = tmp_path / "raw" / "shirt.jpg"
    _write_raw_garment(raw_front)
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True)

    # Pre-existing Tier B studio cut at out_dir / "shirt.jpg"
    tier_b_cut = out_dir / "shirt.jpg"
    tier_b_bytes = b"preserved-tier-b-studio-jpeg-payload"
    tier_b_cut.write_bytes(tier_b_bytes)

    vton_backend = TrackedVtonBackend(cuda=cuda, events=events)
    plugin = CatVTONPlugin(
        backend=vton_backend,
        template_registry=templates,
        release_after_batch=False,
    )
    orchestrator = VRAMOrchestrator(backend=cuda)

    # Caller accidentally passes output_image_path=tier_b_cut ("shirt.jpg")
    spec = StudioRenderSpec(
        sku_id="sku_guard_01",
        source_image_path=raw_front,
        output_image_path=tier_b_cut,
        media_role=MediaRole.STUDIO_VTON,
        enable_virtual_tryon=True,
        model_template_id="mens_minimal_01",
        garment_category="청바지",
        release_after_batch=False,
    )
    outcome = plugin.execute_tryon(
        spec,
        orchestrator=orchestrator,
        protected_paths=(tier_b_cut,),
    )

    assert outcome.succeeded is True
    assert outcome.output_image_path == out_dir / "vton_shirt.jpg"
    assert (out_dir / "vton_shirt.jpg").is_file()
    assert tier_b_cut.read_bytes() == tier_b_bytes
    assert vton_backend.seen_calls[-1][2] == GarmentPart.LOWER.value

    # With release_after_batch=False, Tier C stays loaded until idle eviction or unload_all()
    assert plugin.is_loaded is True
    assert orchestrator.vram_snapshot_mb().allocated_mb == 9_500
    orchestrator.unload_all()
    assert plugin.is_loaded is False
    assert orchestrator.vram_snapshot_mb().allocated_mb == 0


def test_model_template_registry_and_lazy_catvton_bf16_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate ModelTemplateRegistry guardrails and zero-download LazyCatVtonBackend BF16 setup."""
    templates_dir = tmp_path / "vton_templates"
    registry = ModelTemplateRegistry.seed_minimal_templates(templates_dir)

    assert registry.available_template_ids() == (
        "kids_minimal_01",
        "mens_minimal_01",
        "womens_minimal_01",
    )
    mens_path = registry.validate("mens_minimal_01")
    womens_path = registry.validate("womens_minimal_01")
    kids_path = registry.validate("kids_minimal_01")
    assert mens_path.is_file()
    assert womens_path.is_file()
    assert kids_path.is_file()
    assert registry.select_for_gender(GenderTarget.MEN) == "mens_minimal_01"
    assert registry.select_for_gender(GenderTarget.WOMEN) == "womens_minimal_01"
    assert registry.select_for_gender(GenderTarget.KIDS) == "kids_minimal_01"
    assert registry.select_for_gender(GenderTarget.UNISEX) == "mens_minimal_01"

    adults_only = ModelTemplateRegistry.seed_minimal_templates(
        tmp_path / "adults_only",
        template_ids=("mens_minimal_01", "womens_minimal_01"),
    )
    with pytest.raises(ModelTemplateError, match="kids_minimal_01.jpg"):
        adults_only.select_for_gender(GenderTarget.KIDS)
    with pytest.raises(ModelTemplateError):
        registry.resolve("../traversal")
    with pytest.raises(ModelTemplateNotFoundError):
        registry.resolve("nonexistent_template_99")

    corrupt_file = templates_dir / "corrupt_01.jpg"
    corrupt_file.write_bytes(b"not-a-valid-image")
    with pytest.raises(ModelTemplateError, match="not a valid image"):
        registry.resolve("corrupt_01")

    tiny_file = templates_dir / "tiny_01.jpg"
    Image.new("RGB", (32, 32), (200, 200, 200)).save(tiny_file, format="JPEG")
    with pytest.raises(ModelTemplateError, match="64x64"):
        registry.resolve("tiny_01")

    assert normalize_garment_part("UPPER") == "upper"
    assert infer_garment_part("원피스") == "overall"
    assert infer_garment_part("슬랙스") == "lower"
    assert infer_garment_part("가디건") == "upper"

    # Exercise LazyCatVtonBackend with injected fake torch + pipeline_loader (zero downloads)
    hf_cache = tmp_path / "hf_cache"
    monkeypatch.setenv("HUGGINGFACE_HUB_CACHE", str(hf_cache))

    loader_calls: list[dict[str, Any]] = []
    pipe_calls: list[dict[str, Any]] = []

    class FakeGenerator:
        def __init__(self, device: str = "cuda") -> None:
            self.device = device
            self.seed: int | None = None

        def manual_seed(self, seed: int) -> FakeGenerator:
            self.seed = seed
            return self

    fake_torch = SimpleNamespace(
        bfloat16="torch.bfloat16",
        float16="torch.float16",
        cuda=SimpleNamespace(is_available=lambda: True),
        Generator=FakeGenerator,
        inference_mode=nullcontext,
    )

    def fake_pipeline(**kwargs: Any) -> Any:
        pipe_calls.append(kwargs)
        return SimpleNamespace(images=[Image.new("RGB", (768, 1_024), (90, 120, 150))])

    def fake_loader(**kwargs: Any) -> Any:
        loader_calls.append(kwargs)
        return fake_pipeline

    lazy_backend = LazyCatVtonBackend(
        use_bf16=True,
        seed=777,
        torch_module=fake_torch,
        pipeline_loader=fake_loader,
    )
    assert isinstance(lazy_backend, VtonBackend)
    assert lazy_backend.is_loaded is False

    garment_img = Image.new("RGB", (600, 800), (140, 40, 40))
    synthesized = lazy_backend.generate_tryon(garment_img, mens_path, "upper")

    assert lazy_backend.is_loaded is True
    assert lazy_backend.active_dtype == "torch.bfloat16"
    assert len(loader_calls) == 1
    assert loader_calls[0]["torch_dtype"] == "torch.bfloat16"
    assert loader_calls[0]["cache_dir"] == str(hf_cache)
    assert len(pipe_calls) == 1
    assert pipe_calls[0]["garment_part"] == "upper"
    assert pipe_calls[0]["prompt"]
    assert pipe_calls[0]["negative_prompt"]
    assert pipe_calls[0]["generator"].seed == 777
    assert synthesized.size == (768, 1_024)
    assert synthesized.mode == "RGB"

    lazy_backend.unload()
    assert lazy_backend.is_loaded is False
    assert lazy_backend.active_dtype is None


def test_catvton_nested_attention_checkpoint_and_numeric_state_dict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolve dataset-nested files and map numeric checkpoint keys to UNet self-attention."""
    snapshot = tmp_path / "snapshot"
    expected_checkpoint = (
        snapshot / "vitonhd-16k-512" / "attention" / "model.safetensors"
    )
    expected_checkpoint.parent.mkdir(parents=True)
    expected_checkpoint.touch()
    (snapshot / "dresscode-16k-512" / "attention").mkdir(parents=True)
    (snapshot / "dresscode-16k-512" / "attention" / "model.safetensors").touch()

    backend = LazyCatVtonBackend()
    assert backend._resolve_attention_weights(snapshot) == expected_checkpoint
    preferred_checkpoint = snapshot / "mix-48k-1024" / "attention" / "model.safetensors"
    preferred_checkpoint.parent.mkdir(parents=True)
    preferred_checkpoint.touch()
    assert backend._resolve_attention_weights(snapshot) == preferred_checkpoint

    class ProcessorUNet:
        attn_processors = {
            "down_blocks.0.attentions.0.attn1.processor": object(),
            "down_blocks.0.attentions.0.attn2.processor": object(),
            "mid_block.attentions.0.attn2.processor": object(),
        }

        def set_attn_processor(self, processors: dict[str, Any]) -> None:
            self.attn_processors = processors

    processor_unet = ProcessorUNet()
    self_attention_processor = processor_unet.attn_processors[
        "down_blocks.0.attentions.0.attn1.processor"
    ]
    backend._disable_cross_attention(processor_unet)
    assert (
        processor_unet.attn_processors["down_blocks.0.attentions.0.attn1.processor"]
        is self_attention_processor
    )
    for name in (
        "down_blocks.0.attentions.0.attn2.processor",
        "mid_block.attentions.0.attn2.processor",
    ):
        processor = processor_unet.attn_processors[name]
        assert isinstance(processor, catvton_module.SkipAttnProcessor)
        sentinel = object()
        assert processor(None, sentinel, encoder_hidden_states=object()) is sentinel

    expected_shapes = {
        "to_q.weight": (4, 4),
        "to_k.weight": (4, 4),
        "to_v.weight": (4, 4),
        "to_out.0.weight": (4, 4),
        "to_out.0.bias": (4,),
    }
    state = {
        f"0.{key}": SimpleNamespace(shape=shape, value=key)
        for key, shape in expected_shapes.items()
    }
    loaded: dict[str, Any] = {}

    class FakeAttention:
        def state_dict(self) -> dict[str, Any]:
            return {
                key: SimpleNamespace(shape=shape)
                for key, shape in expected_shapes.items()
            }

        def load_state_dict(self, values: dict[str, Any], *, strict: bool) -> Any:
            assert strict is False
            loaded.update(values)
            return SimpleNamespace(unexpected_keys=[])

    attention = FakeAttention()

    class FakeUNet:
        attn_processors = {"down_blocks.0.attentions.0.attn1.processor": object()}

        def get_submodule(self, name: str) -> FakeAttention:
            assert name == "down_blocks.0.attentions.0.attn1"
            return attention

    original_import_module = catvton_module.importlib.import_module

    def fake_import_module(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "safetensors.torch":
            return SimpleNamespace(load_file=lambda *_args, **_kwargs: state)
        return original_import_module(name, *args, **kwargs)

    monkeypatch.setattr(catvton_module.importlib, "import_module", fake_import_module)
    backend._load_attention_state_dict(FakeUNet(), expected_checkpoint)

    assert set(loaded) == set(expected_shapes)
    assert all(loaded[key].value == key for key in expected_shapes)


def test_upper_template_mask_tracks_white_shirt_pixels_without_shoulder_polygons() -> None:
    template = Image.new("RGB", (100, 100), (220, 220, 220))
    draw = ImageDraw.Draw(template)
    draw.rectangle((40, 24, 60, 62), fill=(250, 250, 250))
    draw.rectangle((30, 30, 40, 43), fill=(250, 250, 250))
    draw.rectangle((60, 30, 70, 43), fill=(250, 250, 250))

    mask = catvton_module._build_template_garment_mask(template, "upper")

    assert mask.getpixel((50, 40)) > 240
    assert mask.getpixel((32, 35)) > 240
    assert mask.getpixel((20, 35)) == 0
    assert mask.getpixel((50, 75)) == 0


def test_lazy_catvton_backend_runs_mocked_concatenated_cfg_inference(
    tmp_path: Path,
) -> None:
    """Exercise the real backend denoising path without loading/downloads of model weights."""
    torch = pytest.importorskip("torch")
    template_path = tmp_path / "mens_minimal_01.jpg"
    Image.new("RGB", (64, 64), (238, 238, 238)).save(template_path, format="JPEG")
    captured: dict[str, Any] = {}

    class FakeVae:
        config = SimpleNamespace(scaling_factor=1.0)

        def encode(self, image: Any) -> Any:
            captured.setdefault("vae_input_shapes", []).append(tuple(image.shape))
            reduced = torch.nn.functional.interpolate(
                image.float(),
                size=(image.shape[-2] // 8, image.shape[-1] // 8),
                mode="nearest",
            )
            latent = torch.cat((reduced, reduced[:, :1]), dim=1).to(image.dtype)
            return SimpleNamespace(latent_dist=SimpleNamespace(sample=lambda **_kwargs: latent))

        def decode(self, latent: Any) -> Any:
            captured["decoded_latent_shape"] = tuple(latent.shape)
            sample = torch.nn.functional.interpolate(
                latent[:, :3].float(),
                scale_factor=8,
                mode="nearest",
            )
            return SimpleNamespace(sample=sample.to(latent.dtype))

    class FakeUNet:
        def __call__(self, model_input: Any, timestep: Any, *, encoder_hidden_states: Any) -> Any:
            del timestep
            captured["unet_input_shape"] = tuple(model_input.shape)
            captured["encoder_hidden_states"] = encoder_hidden_states
            captured["unet_input"] = model_input.detach().cpu()
            return SimpleNamespace(sample=torch.zeros_like(model_input[:, :4]))

    class FakeScheduler:
        init_noise_sigma = 1.0
        timesteps: list[int] = []

        def set_timesteps(self, steps: int, *, device: str) -> None:
            del device
            self.timesteps = list(range(steps, 0, -1))

        def scale_model_input(self, sample: Any, timestep: Any) -> Any:
            del timestep
            return sample

        def step(self, prediction: Any, timestep: Any, sample: Any) -> Any:
            del prediction, timestep
            return SimpleNamespace(prev_sample=sample)

    def tokenizer(prompt: str, **_kwargs: Any) -> Any:
        del prompt
        return SimpleNamespace(input_ids=torch.zeros((1, 4), dtype=torch.long))

    class FakeTextEncoder:
        def __call__(self, input_ids: Any) -> tuple[Any]:
            return (torch.zeros((input_ids.shape[0], 4, 8), dtype=torch.bfloat16),)

    fake_pipeline = SimpleNamespace(
        unet=FakeUNet(),
        vae=FakeVae(),
        scheduler=FakeScheduler(),
        tokenizer=SimpleNamespace(__call__=tokenizer, model_max_length=4),
        text_encoder=FakeTextEncoder(),
    )

    # SimpleNamespace doesn't implement __call__ from an attribute; use a callable tokenizer.
    class FakeTokenizer:
        model_max_length = 4

        def __call__(self, prompt: str, **kwargs: Any) -> Any:
            return tokenizer(prompt, **kwargs)

    fake_pipeline.tokenizer = FakeTokenizer()
    backend = LazyCatVtonBackend(
        device="cpu",
        target_size=(64, 64),
        num_inference_steps=2,
        torch_module=torch,
        pipeline_loader=lambda **_kwargs: fake_pipeline,
    )

    garment = Image.new("RGB", (64, 64), (250, 250, 250))
    ImageDraw.Draw(garment).rectangle((18, 10, 46, 54), fill=(30, 80, 160))
    result = backend.generate_tryon(garment, template_path, "upper")

    assert result.size == (64, 64)
    assert result.mode == "RGB"
    assert captured["vae_input_shapes"][0] == (1, 3, 64, 128)
    assert captured["unet_input_shape"][1] == 9
    assert captured["unet_input_shape"][0] == 2
    assert captured["encoder_hidden_states"] is None
    # The CFG unconditional row has a blank right-hand garment latent; the conditional
    # row carries the actual garment, while both rows retain the same one-channel mask.
    unet_input = captured["unet_input"]
    assert torch.count_nonzero(unet_input[0, 5:, :, 8:]) == 0
    assert torch.count_nonzero(unet_input[1, 5:, :, 8:]) > 0
    assert captured["decoded_latent_shape"] == (1, 4, 8, 8)
