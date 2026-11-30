"""Shared GPU studio specifications, outcomes, and plugin contracts (Layer 1.5).

Kept free of heavy runtime imports and worker/compositor dependencies so ``worker.py``,
``shadow_compositor.py``, and ``vton_catvton.py`` form a strict acyclic import graph.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from nnos.domain.enums import MediaRole
from nnos.gpu.vram_orchestrator import GpuModelHandle, GPUTier


def _validate_canvas_and_shadow(
    *,
    canvas_width: int,
    canvas_height: int,
    background_rgb: tuple[int, int, int],
    padding_ratio: float,
    shadow_opacity: float,
    model_template_id: str,
    garment_part: str,
) -> None:
    if canvas_width < 64 or canvas_height < 64:
        raise ValueError(
            f"Canvas dimensions must be >= 64x64, got {canvas_width}x{canvas_height}"
        )
    if len(background_rgb) != 3 or any(not (0 <= ch <= 255) for ch in background_rgb):
        raise ValueError(f"background_rgb must be 3 ints in 0..255, got {background_rgb}")
    if not (0.0 <= padding_ratio < 0.5):
        raise ValueError(f"padding_ratio must be in [0.0, 0.5), got {padding_ratio}")
    if not (0.0 <= shadow_opacity <= 1.0):
        raise ValueError(f"shadow_opacity must be in [0.0, 1.0], got {shadow_opacity}")
    if not model_template_id.strip():
        raise ValueError("model_template_id must be non-empty")
    if not garment_part.strip():
        raise ValueError("garment_part must be non-empty")


@dataclass(frozen=True, slots=True)
class StudioRenderSpec:
    """Input specification for Tier-B (BiRefNet shadow) and Tier-C (CatVTON) studio plugins."""

    sku_id: str
    source_image_path: Path
    output_image_path: Path
    media_role: MediaRole = MediaRole.STUDIO_SHADOW
    canvas_width: int = 1_200
    canvas_height: int = 1_200
    background_rgb: tuple[int, int, int] = (255, 255, 255)
    padding_ratio: float = 0.08
    enable_natural_shadow: bool = True
    shadow_opacity: float = 0.22
    garment_category: str = ""
    person_reference_path: Path | None = None
    seed: int = 42
    extra_options: dict[str, Any] = field(default_factory=dict)
    enable_virtual_tryon: bool = False
    model_template_id: str = "mens_minimal_01"
    garment_part: str = "upper"
    release_after_batch: bool = True
    output_dir: Path | None = None

    def __post_init__(self) -> None:
        if not self.sku_id.strip():
            raise ValueError("StudioRenderSpec.sku_id must be non-empty")
        if self.media_role == MediaRole.ORIGINAL:
            raise ValueError(
                "StudioRenderSpec.media_role must be STUDIO_SHADOW or STUDIO_VTON, not ORIGINAL"
            )
        _validate_canvas_and_shadow(
            canvas_width=self.canvas_width,
            canvas_height=self.canvas_height,
            background_rgb=self.background_rgb,
            padding_ratio=self.padding_ratio,
            shadow_opacity=self.shadow_opacity,
            model_template_id=self.model_template_id,
            garment_part=self.garment_part,
        )


@dataclass(frozen=True, slots=True)
class StudioPipelineSpec:
    """Batch pipeline options for ``LocalGPUWorker.render_studio_assets`` (Tier B + optional C)."""

    output_dir: Path
    canvas_width: int = 1_200
    canvas_height: int = 1_200
    background_rgb: tuple[int, int, int] = (255, 255, 255)
    padding_ratio: float = 0.08
    enable_natural_shadow: bool = True
    shadow_opacity: float = 0.22
    enable_virtual_tryon: bool = False
    model_template_id: str = "mens_minimal_01"
    garment_part: str = "upper"
    garment_category: str = ""
    person_reference_path: Path | None = None
    release_after_batch: bool = True
    seed: int = 42
    extra_options: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_canvas_and_shadow(
            canvas_width=self.canvas_width,
            canvas_height=self.canvas_height,
            background_rgb=self.background_rgb,
            padding_ratio=self.padding_ratio,
            shadow_opacity=self.shadow_opacity,
            model_template_id=self.model_template_id,
            garment_part=self.garment_part,
        )


@dataclass(frozen=True, slots=True)
class StudioRenderResult:
    """Output artifact metadata returned by a ``StudioPlugin`` render pass."""

    output_image_path: Path
    output_sha256: str
    media_role: MediaRole
    plugin_id: str
    tier: GPUTier
    elapsed_ms: int = 0


@dataclass(frozen=True, slots=True)
class VtonRenderOutcome:
    """Isolated execution outcome for optional Tier-C CatVTON virtual try-on.

    Guarantees that Tier-C failures (``VramInsufficientError``, CUDA OOM, missing templates, or
    diffusion backend errors) never propagate over already-rendered Tier-B studio cuts.
    """

    succeeded: bool
    skipped: bool = False
    fallback_preserved: bool = True
    render_result: StudioRenderResult | None = None
    output_image_path: Path | None = None
    template_id: str | None = None
    error_type: str | None = None
    error_detail: str | None = None
    vram_released: bool = False


@dataclass(frozen=True, slots=True)
class StudioAssetBundle:
    """Combined Tier-B studio shadow renders and optional Tier-C VTON outcome for a single SKU."""

    sku_id: str
    studio_results: tuple[StudioRenderResult, ...]
    vton_outcome: VtonRenderOutcome

    @property
    def studio_image_paths(self) -> tuple[Path, ...]:
        """Paths to all rendered Tier-B ``STUDIO_SHADOW`` JPEGs."""
        return tuple(item.output_image_path for item in self.studio_results)

    @property
    def vton_result(self) -> StudioRenderResult | None:
        """Rendered Tier-C ``STUDIO_VTON`` metadata when virtual try-on succeeded."""
        return self.vton_outcome.render_result

    @property
    def vton_image_path(self) -> Path | None:
        """Path to ``vton_<stem>.jpg`` when virtual try-on succeeded, else ``None``."""
        return self.vton_outcome.output_image_path

    @property
    def all_output_paths(self) -> tuple[Path, ...]:
        """All generated studio asset paths (Tier-B cuts followed by optional Tier-C VTON)."""
        if self.vton_image_path is not None:
            return (*self.studio_image_paths, self.vton_image_path)
        return self.studio_image_paths


@runtime_checkable
class StudioPlugin(GpuModelHandle, Protocol):
    """Pluggable GPU studio renderer contract (PR-2.3 BiRefNet / PR-2.4 CatVTON)."""

    @property
    def media_role(self) -> MediaRole:
        """Derivative media role produced by this plugin (``STUDIO_SHADOW`` or ``STUDIO_VTON``)."""
        ...

    def render(self, spec: StudioRenderSpec) -> StudioRenderResult:
        """Execute studio rendering on a loaded plugin and write its output JPEG."""
        ...


__all__ = [
    "StudioAssetBundle",
    "StudioPipelineSpec",
    "StudioPlugin",
    "StudioRenderResult",
    "StudioRenderSpec",
    "VtonRenderOutcome",
]
