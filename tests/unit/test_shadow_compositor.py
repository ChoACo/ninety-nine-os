"""Unit tests for PR-2.3 Tier-B BiRefNet segmentation and natural shadow compositing."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageDraw

from nnos.domain.enums import ShotType
from nnos.gpu import (
    BiRefNetSegmenter,
    CpuFallbackBackend,
    GpuModelHandle,
    GPUTier,
    LocalGPUWorker,
    ModelIntegrityError,
    SegmentationBackend,
    StudioPlugin,
    StudioRenderSpec,
    StudioShadowCompositor,
    VRAMOrchestrator,
    compute_sha256,
    is_studio_eligible_shot,
    resolve_u2net_model_path,
    verify_sha256,
)


@dataclass
class FakeSegmentationBackend:
    """Deterministic segmentation backend that never downloads or touches a GPU."""

    garment_size: tuple[int, int] = (500, 600)
    garment_color: tuple[int, int, int, int] = (186, 58, 58, 255)
    fail_on_load: bool = False
    fail_on_segment: bool = False
    load_count: int = 0
    unload_count: int = 0
    segment_calls: int = 0

    def load(self) -> None:
        self.load_count += 1
        if self.fail_on_load:
            raise RuntimeError("simulated BiRefNet CUDA load failure")

    def unload(self) -> None:
        self.unload_count += 1

    def segment_rgba(self, image: Image.Image) -> Image.Image:
        self.segment_calls += 1
        if self.fail_on_segment:
            raise RuntimeError("simulated BiRefNet CUDA inference failure")

        width, height = image.size
        garment_width, garment_height = self.garment_size
        rgba = Image.new("RGBA", image.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(rgba)
        left = (width - garment_width) // 2
        top = (height - garment_height) // 2
        draw.rounded_rectangle(
            (left, top, left + garment_width, top + garment_height),
            radius=min(garment_width, garment_height) // 8,
            fill=self.garment_color,
        )
        return rgba


def _write_source(path: Path, size: tuple[int, int] = (800, 800)) -> None:
    Image.new("RGB", size, (205, 205, 205)).save(path, format="JPEG")


def _make_spec(
    tmp_path: Path,
    *,
    enable_natural_shadow: bool = True,
    source_name: str = "raw_front.jpg",
    output_name: str = "studio_front.jpg",
    extra_options: dict[str, object] | None = None,
) -> StudioRenderSpec:
    source_path = tmp_path / source_name
    if not source_path.exists():
        _write_source(source_path)
    return StudioRenderSpec(
        sku_id="sku_studio_001",
        source_image_path=source_path,
        output_image_path=tmp_path / output_name,
        enable_natural_shadow=enable_natural_shadow,
        extra_options={} if extra_options is None else extra_options,
    )


def _garment_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    """Locate the synthetic red garment in a rendered JPEG."""

    red, green, blue = image.convert("RGB").split()
    red_mask = red.point(lambda value: 255 if value > 140 else 0).convert("1")
    green_mask = green.point(lambda value: 255 if value < 120 else 0).convert("1")
    blue_mask = blue.point(lambda value: 255 if value < 120 else 0).convert("1")
    mask = ImageChops.logical_and(
        ImageChops.logical_and(red_mask, green_mask),
        blue_mask,
    )
    bbox = mask.getbbox()
    assert bbox is not None
    return bbox


def _mean_luminance(image: Image.Image, box: tuple[int, int, int, int]) -> float:
    histogram = image.crop(box).convert("L").histogram()
    pixel_count = sum(histogram)
    assert pixel_count > 0
    weighted = sum(index * count for index, count in enumerate(histogram))
    return weighted / pixel_count


def _open_rgb(path: Path) -> Image.Image:
    with Image.open(path) as opened:
        return opened.convert("RGB").copy()


def test_render_outputs_square_gradient_canvas_with_centered_garment(tmp_path: Path) -> None:
    backend = FakeSegmentationBackend()
    compositor = StudioShadowCompositor(segmenter=backend)
    spec = _make_spec(tmp_path)

    result = compositor.render(spec)

    assert result.output_image_path == spec.output_image_path
    assert result.output_image_path.is_file()
    assert result.output_sha256 == compute_sha256(result.output_image_path)
    assert result.plugin_id == "studio_shadow_v2"
    assert result.tier == GPUTier.TIER_B_STUDIO

    rendered = _open_rgb(result.output_image_path)
    assert rendered.size == (1_200, 1_200)

    top_pixel = rendered.getpixel((24, 24))
    bottom_pixel = rendered.getpixel((24, 1_175))
    assert top_pixel[0] > bottom_pixel[0] + 6
    assert abs(top_pixel[0] - 248) <= 5
    assert abs(top_pixel[1] - 249) <= 5
    assert abs(top_pixel[2] - 250) <= 5
    assert abs(bottom_pixel[0] - 236) <= 5
    assert abs(bottom_pixel[1] - 239) <= 5
    assert abs(bottom_pixel[2] - 242) <= 5
    assert top_pixel != (255, 255, 255)

    left, top, right, bottom = _garment_bbox(rendered)
    assert abs(left - (1_200 - right)) <= 2
    assert abs(top - (1_200 - bottom)) <= 2
    assert left >= 150
    assert top >= 80


def test_exif_orientation_six_keeps_cutout_pixels_in_upright_coordinates(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "portrait_exif_6.jpg"
    source = Image.new("RGB", (80, 40), "blue")
    ImageDraw.Draw(source).rectangle((40, 0, 79, 39), fill="red")
    exif = Image.Exif()
    exif[274] = 6
    source.save(source_path, format="JPEG", quality=100, exif=exif)

    class SourcePreservingBackend:
        seen_size: tuple[int, int] | None = None

        def segment_rgba(self, image: Image.Image) -> Image.Image:
            self.seen_size = image.size
            return image.convert("RGB").convert("RGBA")

    backend = SourcePreservingBackend()
    compositor = StudioShadowCompositor(segmenter=backend)
    result = compositor.render(
        _make_spec(
            tmp_path,
            source_name=source_path.name,
            output_name="portrait_studio.jpg",
        )
    )

    rendered = _open_rgb(result.output_image_path)
    assert backend.seen_size == (40, 80)
    red_mask = Image.eval(rendered.getchannel("R"), lambda value: 255 if value > 150 else 0)
    not_green = Image.eval(rendered.getchannel("G"), lambda value: 255 if value < 100 else 0)
    not_blue = Image.eval(rendered.getchannel("B"), lambda value: 255 if value < 100 else 0)
    red_mask = ImageChops.logical_and(
        ImageChops.logical_and(red_mask.convert("1"), not_green.convert("1")),
        not_blue.convert("1"),
    )
    blue_mask = Image.eval(
        rendered.getchannel("B"), lambda value: 255 if value > 150 else 0
    )
    blue_mask = ImageChops.logical_and(
        ImageChops.logical_and(
            blue_mask.convert("1"),
            Image.eval(
                rendered.getchannel("R"), lambda value: 255 if value < 100 else 0
            ).convert("1"),
        ),
        not_green.convert("1"),
    )
    garment_mask = ImageChops.logical_or(red_mask, blue_mask)
    assert garment_mask.getbbox() is not None
    left, top, right, bottom = garment_mask.getbbox()  # type: ignore[misc]
    assert bottom - top > right - left
    assert rendered.getpixel((600, 350))[2] > rendered.getpixel((600, 350))[0]
    assert rendered.getpixel((600, 850))[0] > rendered.getpixel((600, 850))[2]


def test_natural_shadow_darkens_pixels_below_garment(tmp_path: Path) -> None:
    compositor = StudioShadowCompositor(segmenter=FakeSegmentationBackend())
    shadow_result = compositor.render(
        _make_spec(tmp_path, enable_natural_shadow=True, output_name="shadow_on.jpg")
    )
    plain_result = compositor.render(
        _make_spec(tmp_path, enable_natural_shadow=False, output_name="shadow_off.jpg")
    )

    shadowed = _open_rgb(shadow_result.output_image_path)
    plain = _open_rgb(plain_result.output_image_path)

    left, _, right, bottom = _garment_bbox(shadowed)
    strip = (left + 40, bottom + 4, right - 40, min(1_200, bottom + 48))
    shadow_luma = _mean_luminance(shadowed, strip)
    plain_luma = _mean_luminance(plain, strip)
    assert shadow_luma < plain_luma - 8.0

    # The gradient backdrop far away from the garment stays identical in both renders.
    corner_strip = (10, 50, 60, 150)
    assert abs(_mean_luminance(shadowed, corner_strip) - _mean_luminance(plain, corner_strip)) < 2.0


def test_only_front_and_back_shots_are_studio_eligible(tmp_path: Path) -> None:
    compositor = StudioShadowCompositor(segmenter=FakeSegmentationBackend())

    for shot_type in (ShotType.FRONT, ShotType.BACK):
        assert compositor.is_studio_eligible_shot(shot_type) is True
        assert is_studio_eligible_shot(shot_type) is True

    for shot_type in (
        ShotType.UPPER,
        ShotType.DETAIL,
        ShotType.DEFECT,
        ShotType.TAG,
        ShotType.CARE_LABEL,
        ShotType.ETC,
        ShotType.UNKNOWN,
    ):
        assert compositor.is_studio_eligible_shot(shot_type) is False
        assert is_studio_eligible_shot(shot_type) is False

    with pytest.raises(ValueError, match="FRONT/BACK"):
        compositor.render(
            _make_spec(tmp_path, extra_options={"shot_type": ShotType.UPPER})
        )


def test_output_dir_stores_clean_jpg_without_studio_suffix_collision(tmp_path: Path) -> None:
    output_dir = tmp_path / "studio_out"
    compositor = StudioShadowCompositor(
        segmenter=FakeSegmentationBackend(),
        output_dir=output_dir,
    )
    spec = _make_spec(
        tmp_path,
        source_name="sku42_front_studio.jpg",
        output_name="ignored.png",
    )

    result = compositor.render(spec)

    assert result.output_image_path == output_dir / "sku42_front.jpg"
    assert result.output_image_path.suffix == ".jpg"
    assert "_studio" not in result.output_image_path.stem
    assert result.output_image_path.is_file()
    with Image.open(result.output_image_path) as opened:
        assert opened.format == "JPEG"
        assert opened.size == (1_200, 1_200)


def test_local_gpu_worker_loads_runs_and_idle_unloads_tier_b_plugin(tmp_path: Path) -> None:
    backend = FakeSegmentationBackend()
    plugin = StudioShadowCompositor(
        segmenter=backend,
        output_dir=tmp_path / "studio_out",
    )
    assert isinstance(plugin, StudioPlugin)
    assert isinstance(plugin, GpuModelHandle)
    assert plugin.tier == GPUTier.TIER_B_STUDIO
    assert plugin.required_tier == GPUTier.TIER_B_STUDIO
    assert plugin.estimated_vram_mb == 2_000

    spec = _make_spec(tmp_path)
    orchestrator = VRAMOrchestrator(backend=CpuFallbackBackend())
    with LocalGPUWorker(orchestrator, idle_poll_interval_sec=None) as worker:
        result = worker.run_studio_plugin(plugin, spec)

        assert result.output_image_path.is_file()
        assert result.tier == GPUTier.TIER_B_STUDIO
        assert plugin.is_loaded is True
        assert backend.load_count == 1
        assert worker.current_tier == GPUTier.TIER_B_STUDIO
        assert orchestrator.is_model_loaded(plugin.model_id) is True

        evicted = worker.evict_idle(now_monotonic=time.monotonic() + 121.0)

        assert evicted == (plugin.model_id,)
        assert plugin.is_loaded is False
        assert backend.unload_count == 1
        assert worker.current_tier == GPUTier.NONE
        assert orchestrator.is_model_loaded(plugin.model_id) is False


def test_birefnet_segmenter_falls_back_to_cpu_when_primary_load_fails() -> None:
    primary = FakeSegmentationBackend(fail_on_load=True)
    fallback = FakeSegmentationBackend(garment_color=(24, 160, 80, 255))
    segmenter = BiRefNetSegmenter(primary, fallback_backend=fallback)

    assert isinstance(segmenter, SegmentationBackend)
    assert isinstance(segmenter, GpuModelHandle)
    assert segmenter.tier == GPUTier.TIER_B_STUDIO
    assert segmenter.estimated_vram_mb == 2_000

    source = Image.new("RGB", (640, 640), (200, 200, 200))
    rgba = segmenter.segment_rgba(source)

    assert segmenter.is_loaded is True
    assert segmenter.using_cpu_fallback is True
    assert segmenter.active_backend is fallback
    assert primary.load_count == 1
    assert fallback.load_count == 1
    assert fallback.segment_calls == 1
    assert rgba.mode == "RGBA"
    assert rgba.size == source.size

    segmenter.unload()
    assert segmenter.is_loaded is False
    assert fallback.unload_count == 1


def test_birefnet_segmenter_switches_to_cpu_when_cuda_inference_fails() -> None:
    primary = FakeSegmentationBackend(fail_on_segment=True)
    fallback = FakeSegmentationBackend()
    segmenter = BiRefNetSegmenter(primary, fallback_backend=fallback)

    rgba = segmenter.segment_rgba(Image.new("RGB", (400, 500), (190, 190, 190)))

    assert primary.segment_calls == 1
    assert primary.unload_count == 1
    assert fallback.load_count == 1
    assert fallback.segment_calls == 1
    assert segmenter.using_cpu_fallback is True
    assert rgba.size == (400, 500)


def test_sha256_integrity_helper_rejects_tampered_u2net_model(tmp_path: Path) -> None:
    model_path = tmp_path / "u2net.onnx"
    payload = b"fake-u2net-weights-for-deterministic-testing"
    model_path.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()

    assert compute_sha256(model_path) == expected
    assert verify_sha256(model_path, expected.upper()) == expected

    with pytest.raises(ModelIntegrityError) as exc_info:
        verify_sha256(model_path, "0" * 64)
    assert exc_info.value.expected_sha256 == "0" * 64
    assert exc_info.value.actual_sha256 == expected

    with pytest.raises(ValueError, match="64-character"):
        verify_sha256(model_path, "not-a-sha256-digest")


def test_u2net_model_lookup_falls_back_to_project_and_sibling_assets(
    tmp_path: Path,
) -> None:
    project = tmp_path / "ninety-nine-os"
    cache = tmp_path / "model-cache"
    cached_model = cache / "rembg" / "models" / "u2net" / "u2net.onnx"
    project_assets = project / "assets" / "rembg" / "models" / "u2net" / "u2net.onnx"
    shell_root = tmp_path / "ninety-nine-shell"
    shell_assets = shell_root / "assets" / "rembg" / "models" / "u2net" / "u2net.onnx"
    cached_model.parent.mkdir(parents=True)
    project_assets.parent.mkdir(parents=True)
    shell_assets.parent.mkdir(parents=True)
    cached_model.touch()
    project_assets.touch()
    shell_assets.touch()

    assert resolve_u2net_model_path(
        model_cache_root=cache, project_root=project, shell_root=shell_root
    ) == cached_model

    cached_model.unlink()
    assert resolve_u2net_model_path(
        model_cache_root=cache, project_root=project, shell_root=shell_root
    ) == project_assets
    project_assets.unlink()
    assert resolve_u2net_model_path(
        model_cache_root=cache, project_root=project, shell_root=shell_root
    ) == shell_assets
