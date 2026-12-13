"""PR-35 regression tests: PyTorch CUDA fp16 BiRefNet priority, strict ONNX CUDA check,
fast shadow compositing / input downscaling, and AI web-anchor cost gate.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from nnos.gpu._studio_types import StudioRenderSpec
from nnos.gpu.studio.segmenter_birefnet import (
    BiRefNetSegmenter,
    RmbgBiRefNetBackend,
    TorchBiRefNetCudaBackend,
    _downscale_for_segmentation,
)
from nnos.gpu.studio.shadow_compositor import (
    StudioShadowCompositor,
    _build_gradient_background,
    _cached_gradient_background,
    _shadow_layer,
)
from nnos.gpu.vram_orchestrator import GpuError
from nnos.services.analysis_service import AnalysisServiceMixin


def test_downscale_for_segmentation_caps_oversized_photos() -> None:
    huge = Image.new("RGB", (4000, 3000), (120, 120, 120))
    shrunk = _downscale_for_segmentation(huge, max_edge=1600)
    assert shrunk.size == (1600, 1200)

    small = Image.new("RGB", (800, 600), (120, 120, 120))
    unchanged = _downscale_for_segmentation(small, max_edge=1600)
    assert unchanged.size == (800, 600)


def test_rmbg_backend_rejects_silent_cpu_fallback_when_cuda_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces onnxruntime cublasLt64_13.dll missing -> silent CPUExecutionProvider fallback."""
    fake_session = SimpleNamespace(
        inner_session=SimpleNamespace(get_providers=lambda: ["CPUExecutionProvider"])
    )
    fake_rembg = SimpleNamespace(new_session=lambda **_kw: fake_session)
    fake_ort = SimpleNamespace(
        get_available_providers=lambda: [
            "TensorrtExecutionProvider",
            "CUDAExecutionProvider",
            "CPUExecutionProvider",
        ]
    )

    def fake_import(name: str) -> object:
        if name == "rembg":
            return fake_rembg
        if name == "onnxruntime":
            return fake_ort
        raise ImportError(name)

    monkeypatch.setattr("nnos.gpu.studio.segmenter_birefnet.importlib.import_module", fake_import)

    backend = RmbgBiRefNetBackend(require_cuda=True)
    with pytest.raises(GpuError, match="silently fell back to CPU"):
        backend.load()


def test_birefnet_segmenter_defaults_to_torch_cuda_then_rmbg_then_cpu() -> None:
    segmenter = BiRefNetSegmenter()
    assert isinstance(segmenter._primary, TorchBiRefNetCudaBackend)
    assert isinstance(segmenter._secondary_cuda, RmbgBiRefNetBackend)


def test_studio_shadow_compositor_pre_downscales_and_caches_gradient(tmp_path: Path) -> None:
    seen_sizes: list[tuple[int, int]] = []

    class _SpySegmenter:
        def segment_rgba(self, image: Image.Image) -> Image.Image:
            seen_sizes.append(image.size)
            rgba = Image.new("RGBA", image.size, (0, 0, 0, 0))
            draw = ImageDraw.Draw(rgba)
            draw.rectangle(
                (image.width // 4, image.height // 4, image.width * 3 // 4, image.height * 3 // 4),
                fill=(40, 80, 140, 255),
            )
            return rgba

    huge_path = tmp_path / "huge_4000x3000.jpg"
    Image.new("RGB", (3200, 2400), (220, 220, 220)).save(huge_path, format="JPEG", quality=80)
    out_path = tmp_path / "out_studio.jpg"

    compositor = StudioShadowCompositor(segmenter=_SpySegmenter())
    spec = StudioRenderSpec(
        sku_id="sku_fast",
        source_image_path=huge_path,
        output_image_path=out_path,
        canvas_width=1200,
        canvas_height=1200,
        enable_natural_shadow=True,
    )
    result = compositor.render(spec)
    assert result.output_image_path.is_file()
    # 3200x2400 must be pre-downscaled to 1600x1200 before hitting segmenter
    assert seen_sizes == [(1600, 1200)]

    # Gradient cache hits cleanly and returns independent copies
    _cached_gradient_background.cache_clear()
    g1 = _build_gradient_background(600, 600)
    g2 = _build_gradient_background(600, 600)
    assert g1 is not g2
    assert _cached_gradient_background.cache_info().hits >= 1

    # Fast 1/4-res blur produces valid RGBA shadow of exact canvas size
    alpha = Image.new("L", (400, 400), 255)
    shadow = _shadow_layer(
        (1200, 1200), alpha, (400, 400), blur_radius=20, offset=(4, 20), opacity=0.3
    )
    assert shadow.size == (1200, 1200)
    assert shadow.mode == "RGBA"


def test_web_anchor_cost_gate_blocks_everyday_items_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NNOS_WEB_ANCHOR_MODE", raising=False)
    # Default high_end mode: block everyday MAINSTREAM / NON_MAINSTREAM without style_code
    assert not AnalysisServiceMixin._web_anchor_allowed(
        market_tier="MAINSTREAM", style_code=""
    )
    assert not AnalysisServiceMixin._web_anchor_allowed(
        market_tier="NON_MAINSTREAM", style_code=""
    )
    # Allow HIGH_END / LUXURY or explicit style_code
    assert AnalysisServiceMixin._web_anchor_allowed(
        market_tier="HIGH_END", style_code=""
    )
    assert AnalysisServiceMixin._web_anchor_allowed(
        market_tier="MAINSTREAM", style_code="1183C522-200"
    )

    # Explicit overrides
    monkeypatch.setenv("NNOS_WEB_ANCHOR_MODE", "off")
    assert not AnalysisServiceMixin._web_anchor_allowed(
        market_tier="HIGH_END", style_code="ABC-123"
    )
    monkeypatch.setenv("NNOS_WEB_ANCHOR_MODE", "all")
    assert AnalysisServiceMixin._web_anchor_allowed(
        market_tier="NON_MAINSTREAM", style_code=""
    )
