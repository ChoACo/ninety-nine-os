"""Tier-B studio contact-shadow compositor for FRONT/BACK garment shots (PR-2.3).

The compositor turns a segmented RGBA garment cutout into a Bunjang-upload-ready square
JPEG: a soft studio gradient backdrop (``#F8F9FA`` -> ``#ECEFF2``) plus optional natural
contact/ambient shadows derived from the garment alpha mask. It implements the
:class:`~nnos.gpu.worker.StudioPlugin` contract so :class:`~nnos.gpu.worker.LocalGPUWorker`
can load it under ``GPUTier.TIER_B_STUDIO`` and evict it after the 120s idle timeout.
"""

from __future__ import annotations

import logging
import time
from functools import lru_cache
from pathlib import Path
from typing import Final

from PIL import Image, ImageFilter, ImageOps

from nnos.domain.enums import MediaRole, ShotType
from nnos.gpu._studio_types import StudioRenderResult, StudioRenderSpec
from nnos.gpu.studio.background_composer import EditorialBackgroundComposer
from nnos.gpu.studio.segmenter_birefnet import (
    BiRefNetSegmenter,
    LoadableSegmentationBackend,
    SegmentationBackend,
    compute_sha256,
)
from nnos.gpu.vram_orchestrator import GpuError, GPUTier

logger = logging.getLogger(__name__)

STUDIO_PLUGIN_ID: Final[str] = "studio_shadow_v2"
STUDIO_ESTIMATED_VRAM_MB: Final[int] = 2_000
DEFAULT_STUDIO_CANVAS_SIZE: Final[int] = 1_200
BACKGROUND_TOP_RGB: Final[tuple[int, int, int]] = (248, 249, 250)
BACKGROUND_BOTTOM_RGB: Final[tuple[int, int, int]] = (236, 239, 242)
STUDIO_ELIGIBLE_SHOTS: Final[frozenset[ShotType]] = frozenset(
    {ShotType.FRONT, ShotType.BACK}
)

_DEFAULT_JPEG_QUALITY: Final[int] = 92
_STUDIO_SUFFIX: Final[str] = "_studio"
# Shadow geometry is expressed as a fraction of the shorter canvas edge so 1200x1200 and
# larger canvases keep the same visual character.
_SOFT_SHADOW_BLUR_RATIO: Final[float] = 0.018
_CONTACT_SHADOW_BLUR_RATIO: Final[float] = 0.004
_SOFT_SHADOW_OFFSET_RATIO: Final[tuple[float, float]] = (0.003, 0.018)
_CONTACT_SHADOW_OFFSET_RATIO: Final[tuple[float, float]] = (0.001, 0.005)
_SOFT_SHADOW_OPACITY_FACTOR: Final[float] = 0.75


def is_studio_eligible_shot(shot_type: ShotType) -> bool:
    """Return ``True`` only for ``FRONT`` and ``BACK`` shots (``UPPER`` is excluded)."""

    return shot_type in STUDIO_ELIGIBLE_SHOTS


def _validate_rgb(color: tuple[int, int, int], *, field: str) -> None:
    if len(color) != 3 or any(not (0 <= channel <= 255) for channel in color):
        raise ValueError(f"{field} must be 3 ints in 0..255, got {color!r}")


@lru_cache(maxsize=16)
def _cached_gradient_background(
    width: int,
    height: int,
    top_rgb: tuple[int, int, int],
    bottom_rgb: tuple[int, int, int],
) -> Image.Image:
    gradient = Image.linear_gradient("L").resize(
        (width, height),
        Image.Resampling.BILINEAR,
    )
    top_layer = Image.new("RGB", (width, height), top_rgb)
    bottom_layer = Image.new("RGB", (width, height), bottom_rgb)
    return Image.composite(bottom_layer, top_layer, gradient)


def _build_gradient_background(
    width: int,
    height: int,
    *,
    top_rgb: tuple[int, int, int] = BACKGROUND_TOP_RGB,
    bottom_rgb: tuple[int, int, int] = BACKGROUND_BOTTOM_RGB,
) -> Image.Image:
    """Create a deterministic vertical studio gradient from ``top_rgb`` to ``bottom_rgb``."""

    if width <= 0 or height <= 0:
        raise ValueError(f"background size must be positive, got {width}x{height}")
    _validate_rgb(top_rgb, field="top_rgb")
    _validate_rgb(bottom_rgb, field="bottom_rgb")
    return _cached_gradient_background(width, height, top_rgb, bottom_rgb).copy()


def _fit_garment_to_canvas(
    rgba: Image.Image,
    canvas_size: tuple[int, int],
    padding_ratio: float,
) -> tuple[Image.Image, tuple[int, int]]:
    """Crop to visible alpha, scale with padding, and return centered placement."""

    canvas_width, canvas_height = canvas_size
    alpha = rgba.getchannel("A")
    bbox = alpha.getbbox()
    if bbox is None:
        raise ValueError("Segmentation produced an empty alpha mask; cannot center garment")

    content = rgba.crop(bbox)
    available_width = max(1, int(round(canvas_width * (1.0 - 2.0 * padding_ratio))))
    available_height = max(1, int(round(canvas_height * (1.0 - 2.0 * padding_ratio))))
    scale = min(
        available_width / content.width,
        available_height / content.height,
    )
    target_width = max(1, min(available_width, int(round(content.width * scale))))
    target_height = max(1, min(available_height, int(round(content.height * scale))))
    resized = content.resize(
        (target_width, target_height),
        Image.Resampling.LANCZOS,
    )
    position = (
        (canvas_width - target_width) // 2,
        (canvas_height - target_height) // 2,
    )
    return resized, position


def _shadow_layer(
    canvas_size: tuple[int, int],
    garment_alpha: Image.Image,
    position: tuple[int, int],
    *,
    blur_radius: int,
    offset: tuple[int, int],
    opacity: float,
) -> Image.Image:
    """Build a full-canvas black RGBA shadow from the garment alpha silhouette."""

    canvas_width, canvas_height = canvas_size
    alpha = Image.new("L", canvas_size, 0)
    alpha.paste(
        garment_alpha,
        (position[0] + offset[0], position[1] + offset[1]),
    )
    if blur_radius > 0:
        if blur_radius >= 8 and min(canvas_width, canvas_height) >= 600:
            small_size = (max(1, canvas_width // 4), max(1, canvas_height // 4))
            alpha = (
                alpha.resize(small_size, Image.Resampling.BILINEAR)
                .filter(ImageFilter.GaussianBlur(blur_radius / 4.0))
                .resize(canvas_size, Image.Resampling.BILINEAR)
            )
        else:
            alpha = alpha.filter(ImageFilter.GaussianBlur(blur_radius))
    if opacity < 1.0:
        alpha = alpha.point(lambda value: int(round(value * opacity)))
    shadow = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
    shadow.putalpha(alpha)
    return shadow


def _compose_natural_shadow(
    background: Image.Image,
    garment: Image.Image,
    position: tuple[int, int],
    shadow_opacity: float,
) -> Image.Image:
    """Composite an ambient soft shadow plus a tighter contact shadow beneath the garment."""

    if shadow_opacity <= 0.0:
        return background
    canvas_size = background.size
    shorter_edge = min(canvas_size)
    garment_alpha = garment.getchannel("A")

    soft_shadow = _shadow_layer(
        canvas_size,
        garment_alpha,
        position,
        blur_radius=max(1, int(round(shorter_edge * _SOFT_SHADOW_BLUR_RATIO))),
        offset=(
            int(round(canvas_size[0] * _SOFT_SHADOW_OFFSET_RATIO[0])),
            int(round(canvas_size[1] * _SOFT_SHADOW_OFFSET_RATIO[1])),
        ),
        opacity=min(1.0, shadow_opacity * _SOFT_SHADOW_OPACITY_FACTOR),
    )
    contact_shadow = _shadow_layer(
        canvas_size,
        garment_alpha,
        position,
        blur_radius=max(1, int(round(shorter_edge * _CONTACT_SHADOW_BLUR_RATIO))),
        offset=(
            int(round(canvas_size[0] * _CONTACT_SHADOW_OFFSET_RATIO[0])),
            int(round(canvas_size[1] * _CONTACT_SHADOW_OFFSET_RATIO[1])),
        ),
        opacity=shadow_opacity,
    )
    shaded = Image.alpha_composite(background, soft_shadow)
    return Image.alpha_composite(shaded, contact_shadow)


class StudioShadowCompositor:
    """Tier-B BiRefNet + natural contact-shadow studio renderer (``studio_shadow_v2``)."""

    def __init__(
        self,
        segmenter: SegmentationBackend | None = None,
        *,
        segmentation_backend: SegmentationBackend | None = None,
        backend: SegmentationBackend | None = None,
        output_dir: str | Path | None = None,
        background_top_rgb: tuple[int, int, int] = BACKGROUND_TOP_RGB,
        background_bottom_rgb: tuple[int, int, int] = BACKGROUND_BOTTOM_RGB,
        estimated_vram_mb: int = STUDIO_ESTIMATED_VRAM_MB,
        model_id: str = STUDIO_PLUGIN_ID,
        jpeg_quality: int = _DEFAULT_JPEG_QUALITY,
    ) -> None:
        if not model_id.strip():
            raise ValueError("model_id must be non-empty")
        if estimated_vram_mb < 0:
            raise ValueError(
                f"estimated_vram_mb must be >= 0, got {estimated_vram_mb}"
            )
        if not (1 <= jpeg_quality <= 100):
            raise ValueError(f"jpeg_quality must be in [1, 100], got {jpeg_quality}")
        _validate_rgb(background_top_rgb, field="background_top_rgb")
        _validate_rgb(background_bottom_rgb, field="background_bottom_rgb")

        provided = [
            candidate
            for candidate in (segmenter, segmentation_backend, backend)
            if candidate is not None
        ]
        if len(provided) > 1:
            raise ValueError(
                "Pass only one of 'segmenter', 'segmentation_backend', or 'backend'"
            )
        self._segmenter: SegmentationBackend = (
            provided[0] if provided else BiRefNetSegmenter()
        )
        self._output_dir = Path(output_dir) if output_dir is not None else None
        self._background_top_rgb = background_top_rgb
        self._background_bottom_rgb = background_bottom_rgb
        self._estimated_vram_mb = int(estimated_vram_mb)
        self._model_id = model_id.strip()
        self._jpeg_quality = int(jpeg_quality)
        self._loaded = False

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def plugin_id(self) -> str:
        return STUDIO_PLUGIN_ID

    @property
    def tier(self) -> GPUTier:
        return GPUTier.TIER_B_STUDIO

    @property
    def required_tier(self) -> GPUTier:
        """Explicit Tier-B requirement for intake orchestration callers."""

        return GPUTier.TIER_B_STUDIO

    @property
    def media_role(self) -> MediaRole:
        return MediaRole.STUDIO_SHADOW

    @property
    def estimated_vram_mb(self) -> int:
        return self._estimated_vram_mb

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def using_cpu_fallback(self) -> bool:
        """Expose the segmenter's CPU yield state to the VRAM monitor."""
        return bool(getattr(self._segmenter, "using_cpu_fallback", False))

    @property
    def output_dir(self) -> Path | None:
        return self._output_dir

    @staticmethod
    def is_studio_eligible_shot(shot_type: ShotType) -> bool:
        """Return ``True`` only for ``FRONT`` and ``BACK`` shots (``UPPER`` is excluded)."""

        return is_studio_eligible_shot(shot_type)

    def load(self) -> None:
        """Load the attached segmentation backend (BiRefNet or an injected fake)."""

        if self._loaded:
            return
        if isinstance(self._segmenter, LoadableSegmentationBackend):
            self._segmenter.load()
        self._loaded = True

    def load_cpu_fallback(self) -> None:
        """Yield Tier-B BiRefNet to a low-priority CPU backend during external GPU use."""
        cpu_loader = getattr(self._segmenter, "load_cpu_fallback", None)
        if not callable(cpu_loader):
            raise GpuError(
                "Studio segmenter has no CPU-safe fallback for external GPU activity"
            )
        cpu_loader()
        self._loaded = True

    def unload(self) -> None:
        """Release the segmentation backend and its Tier-B VRAM footprint."""

        if not self._loaded:
            return
        if isinstance(self._segmenter, LoadableSegmentationBackend):
            self._segmenter.unload()
        self._loaded = False

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()

    def _open_source(self, path: Path) -> Image.Image:
        if not path.is_file():
            raise FileNotFoundError(f"Studio source image not found: {path}")
        try:
            with Image.open(path) as opened:
                oriented = ImageOps.exif_transpose(opened)
                return oriented.convert("RGB").copy()
        except OSError as exc:
            raise ValueError(f"Studio source image is unreadable: {path}") from exc

    def _segment_source(self, source: Image.Image) -> Image.Image:
        rgba = self._segmenter.segment_rgba(source)
        if rgba.size != source.size:
            rgba = rgba.resize(source.size, Image.Resampling.LANCZOS)
        return rgba

    def _validate_studio_shot(self, spec: StudioRenderSpec) -> None:
        raw_shot = spec.extra_options.get("shot_type")
        if raw_shot is None:
            return
        try:
            shot_type = raw_shot if isinstance(raw_shot, ShotType) else ShotType(str(raw_shot))
        except ValueError as exc:
            raise ValueError(f"Unknown shot_type in extra_options: {raw_shot!r}") from exc
        if not is_studio_eligible_shot(shot_type):
            raise ValueError(
                "Studio shadow correction is only eligible for FRONT/BACK shots, "
                f"got {shot_type.value}"
            )

    def _resolve_output_path(self, spec: StudioRenderSpec) -> Path:
        if self._output_dir is not None:
            stem = spec.source_image_path.stem.strip() or spec.sku_id
            if stem.casefold().endswith(_STUDIO_SUFFIX):
                stem = stem[: -len(_STUDIO_SUFFIX)].rstrip(" _-") or spec.sku_id
            path = self._output_dir / f"{stem}.jpg"
        else:
            path = spec.output_image_path
            if path.suffix.lower() not in {".jpg", ".jpeg"}:
                path = path.with_suffix(".jpg")
        return path

    def render(self, spec: StudioRenderSpec) -> StudioRenderResult:
        """Segment, center on the gradient canvas, add natural shadows, and save JPEG."""

        if spec.media_role != MediaRole.STUDIO_SHADOW:
            raise ValueError(
                f"StudioShadowCompositor requires STUDIO_SHADOW media_role, got {spec.media_role}"
            )
        self._validate_studio_shot(spec)
        self._ensure_loaded()

        started = time.perf_counter()
        canvas_size = (spec.canvas_width, spec.canvas_height)
        source = self._open_source(spec.source_image_path)
        max_work_edge = max(1_600, int(max(canvas_size) * 4 // 3))
        if max(source.size) > max_work_edge:
            scale = max_work_edge / float(max(source.size))
            source = source.resize(
                (
                    max(1, int(round(source.width * scale))),
                    max(1, int(round(source.height * scale))),
                ),
                Image.Resampling.LANCZOS,
            )
        segmented = self._segment_source(source)
        output_path = self._resolve_output_path(spec)
        backgrounds_dir = spec.extra_options.get("backgrounds_dir")
        composer = EditorialBackgroundComposer(
            Path(str(backgrounds_dir)) if backgrounds_dir else None
        )
        composer.compose(
            segmented,
            requested=str(spec.extra_options.get("background_preset", "AUTO")),
            market_tier=str(spec.extra_options.get("market_tier", "")),
            base_list_price_krw=int(spec.extra_options.get("base_list_price_krw", 0)),
            watermark=bool(spec.extra_options.get("watermark", True)),
            natural_shadow=spec.enable_natural_shadow,
            output_path=output_path,
            size=canvas_size,
        )
        elapsed_ms = int((time.perf_counter() - started) * 1_000)
        active = getattr(self._segmenter, "active_backend", self._segmenter)
        logger.info(
            "Studio cutout rendered in %dms via %s (%s -> %s)",
            elapsed_ms,
            type(active).__name__,
            spec.source_image_path.name,
            output_path.name,
        )
        return StudioRenderResult(
            output_image_path=output_path,
            output_sha256=compute_sha256(output_path),
            media_role=MediaRole.STUDIO_SHADOW,
            plugin_id=STUDIO_PLUGIN_ID,
            tier=GPUTier.TIER_B_STUDIO,
        )


__all__ = [
    "BACKGROUND_BOTTOM_RGB",
    "BACKGROUND_TOP_RGB",
    "DEFAULT_STUDIO_CANVAS_SIZE",
    "STUDIO_ELIGIBLE_SHOTS",
    "STUDIO_ESTIMATED_VRAM_MB",
    "STUDIO_PLUGIN_ID",
    "StudioShadowCompositor",
    "is_studio_eligible_shot",
]
