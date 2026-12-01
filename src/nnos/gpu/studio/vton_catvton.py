"""Tier-C optional CatVTON virtual try-on plugin and lazy BF16 backend (PR-2.4).

Design guarantees on RTX 5060 Ti 16GB (``sm_120``):
1. Heavy runtimes (``torch``, ``diffusers``) are imported lazily inside :class:`LazyCatVtonBackend`
   so test suites run 100% deterministically with zero model downloads via :class:`VtonBackend`.
2. Entering ``GPUTier.TIER_C_VTON`` (~9.5 GB) through :class:`VRAMOrchestrator` force-evicts all
   ``TIER_A_PERCEPTION`` and ``TIER_B_STUDIO`` models, runs ``gc.collect() -> synchronize() ->
   empty_cache()``, and enforces ``free_mb >= 11_000`` before loading CatVTON weights.
3. Outputs are always written to ``vton_<stem>.jpg`` via atomic file replacement and are strictly
   forbidden from overwriting raw source captures or existing Tier-B studio shadow JPEGs.
4. ``release_after_batch=True`` (default) uses ``try ... finally`` to unload Tier C immediately
   upon completion, and any ``VramInsufficientError`` / CUDA OOM / backend failure is isolated
   into ``VtonRenderOutcome(succeeded=False, fallback_preserved=True, error_detail=...)``.
"""

from __future__ import annotations

import gc
import importlib
import logging
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Protocol, cast, runtime_checkable

from PIL import Image, ImageDraw, ImageFilter, ImageOps

from nnos.config.paths import default_app_root
from nnos.domain.enums import GenderTarget, MediaRole
from nnos.gpu._studio_types import StudioRenderResult, StudioRenderSpec, VtonRenderOutcome
from nnos.gpu.studio.segmenter_birefnet import compute_sha256
from nnos.gpu.vram_orchestrator import (
    GpuError,
    GPUTier,
    VRAMOrchestrator,
    is_cuda_oom_error,
)

logger = logging.getLogger(__name__)

CATVTON_PLUGIN_ID: Final[str] = "vton_catvton"
CATVTON_ESTIMATED_VRAM_MB: Final[int] = 9_500
DEFAULT_CATVTON_BASE_MODEL: Final[str] = "runwayml/stable-diffusion-inpainting"
DEFAULT_CATVTON_HF_REPO: Final[str] = "zhengchong/CatVTON"
DEFAULT_CATVTON_ATTENTION_SUBFOLDER: Final[str] = "vitonhd-16k-512"
DEFAULT_CATVTON_IMAGE_SIZE: Final[tuple[int, int]] = (768, 1_024)
DEFAULT_VTON_TEMPLATE_ID: Final[str] = "mens_minimal_01"
KNOWN_VTON_TEMPLATE_IDS: Final[tuple[str, ...]] = (
    "mens_minimal_01",
    "womens_minimal_01",
    "kids_minimal_01",
)
VTON_TEMPLATES_DIR_ENV: Final[str] = "NNOS_VTON_TEMPLATES_DIR"
VTON_FILENAME_PREFIX: Final[str] = "vton_"

_DEFAULT_JPEG_QUALITY: Final[int] = 92
_MIN_TEMPLATE_DIMENSION: Final[int] = 64
_STUDIO_SUFFIX: Final[str] = "_studio"
_TEMPLATE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_TEMPLATE_EXTENSIONS: Final[tuple[str, ...]] = (".jpg", ".jpeg", ".png", ".webp")


class GarmentPart(StrEnum):
    """Supported CatVTON garment target regions."""

    UPPER = "upper"
    LOWER = "lower"
    OVERALL = "overall"


_UPPER_KEYWORDS: Final[tuple[str, ...]] = (
    "upper",
    "top",
    "outer",
    "outerwear",
    "jacket",
    "coat",
    "shirt",
    "blouse",
    "knit",
    "sweater",
    "cardigan",
    "hoodie",
    "padding",
    "vest",
    "상의",
    "아우터",
    "자켓",
    "재킷",
    "코트",
    "셔츠",
    "블라우스",
    "니트",
    "스웨터",
    "가디건",
    "패딩",
    "점퍼",
    "조끼",
    "맨투맨",
    "후드",
    "티셔츠",
)

_LOWER_KEYWORDS: Final[tuple[str, ...]] = (
    "lower",
    "bottom",
    "pants",
    "trousers",
    "jeans",
    "denim",
    "slacks",
    "skirt",
    "shorts",
    "하의",
    "바지",
    "팬츠",
    "데님",
    "청바지",
    "슬랙스",
    "스커트",
    "치마",
    "반바지",
)

_OVERALL_KEYWORDS: Final[tuple[str, ...]] = (
    "overall",
    "dress",
    "onepiece",
    "one-piece",
    "jumpsuit",
    "suit",
    "full",
    "원피스",
    "드레스",
    "점프수트",
    "정장",
    "셋업",
)


def normalize_garment_part(raw_part: str) -> str:
    """Normalize ``raw_part`` to one of ``'upper'``, ``'lower'``, or ``'overall'``."""
    token = raw_part.strip().casefold()
    if not token:
        raise ValueError("garment_part must be non-empty")
    if token in {part.value for part in GarmentPart}:
        return token
    if any(keyword in token for keyword in _OVERALL_KEYWORDS):
        return GarmentPart.OVERALL.value
    if any(keyword in token for keyword in _LOWER_KEYWORDS):
        return GarmentPart.LOWER.value
    if any(keyword in token for keyword in _UPPER_KEYWORDS):
        return GarmentPart.UPPER.value
    raise ValueError(
        f"Unsupported garment_part {raw_part!r}; expected one of ('upper', 'lower', 'overall')"
    )


def infer_garment_part(
    garment_category: str = "",
    *,
    explicit_part: str = "",
    default: GarmentPart = GarmentPart.UPPER,
) -> str:
    """Resolve CatVTON ``garment_part`` from an explicit override or Korean/English category."""
    if explicit_part.strip():
        normalized_explicit = normalize_garment_part(explicit_part)
        if explicit_part.strip().casefold() != GarmentPart.UPPER.value or not garment_category:
            return normalized_explicit
    if garment_category.strip():
        try:
            return normalize_garment_part(garment_category)
        except ValueError:
            pass
    if explicit_part.strip():
        return normalize_garment_part(explicit_part)
    return default.value


class ModelTemplateError(GpuError):
    """Raised when a local VTON model template ID or image file is invalid."""


class ModelTemplateNotFoundError(ModelTemplateError, FileNotFoundError):
    """Raised when a local VTON model template image cannot be found on disk."""


def validate_template_path(
    template_path: str | Path,
    *,
    template_id: str | None = None,
) -> Path:
    """Verify that ``template_path`` exists and is a readable image of at least 64x64 pixels."""
    path = Path(template_path)
    label = f"'{template_id}' ({path})" if template_id else str(path)
    if not path.is_file():
        raise ModelTemplateNotFoundError(f"VTON model template file not found: {label}")
    try:
        if path.stat().st_size <= 0:
            raise ModelTemplateError(f"VTON model template file is empty: {label}")
        with Image.open(path) as opened:
            oriented = ImageOps.exif_transpose(opened)
            oriented.load()
            width, height = oriented.size
    except ModelTemplateError:
        raise
    except OSError as exc:
        raise ModelTemplateError(f"VTON model template is not a valid image: {label}") from exc

    if width < _MIN_TEMPLATE_DIMENSION or height < _MIN_TEMPLATE_DIMENSION:
        raise ModelTemplateError(
            f"VTON model template {label} must be >= "
            f"{_MIN_TEMPLATE_DIMENSION}x{_MIN_TEMPLATE_DIMENSION}, got {width}x{height}"
        )
    return path


def default_vton_templates_dir() -> Path:
    """Resolve the default local VTON model template directory."""
    configured = os.environ.get(VTON_TEMPLATES_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve(strict=False)

    repo_assets = Path(__file__).resolve().parents[4] / "assets" / "vton_templates"
    if repo_assets.is_dir():
        return repo_assets
    return (default_app_root() / "vton_templates").resolve(strict=False)


class ModelTemplateRegistry:
    """Local path resolver and image validator for VTON model templates.

    Supports canonical IDs such as ``mens_minimal_01``, ``womens_minimal_01``, and
    ``kids_minimal_01`` stored in a local templates directory or registered explicitly by path.
    """

    def __init__(
        self,
        templates_dir: str | Path | None = None,
        *,
        templates: Mapping[str, str | Path] | None = None,
    ) -> None:
        self._templates_dir = (
            Path(templates_dir).expanduser().resolve(strict=False)
            if templates_dir is not None
            else default_vton_templates_dir()
        )
        self._explicit_templates: dict[str, Path] = {}
        if templates is not None:
            for template_id, raw_path in templates.items():
                self.register(template_id, raw_path)

    @property
    def templates_dir(self) -> Path:
        """Directory searched when a template ID is not explicitly mapped."""
        return self._templates_dir

    @staticmethod
    def _validate_template_id(template_id: str) -> str:
        cleaned = template_id.strip()
        if not cleaned or not _TEMPLATE_ID_PATTERN.fullmatch(cleaned):
            raise ModelTemplateError(
                f"Invalid VTON template_id {template_id!r}; expected alphanumeric/underscore/hyphen"
            )
        return cleaned

    def register(self, template_id: str, path: str | Path) -> Path:
        """Bind ``template_id`` to a local filesystem path."""
        cleaned = self._validate_template_id(template_id)
        resolved = Path(path).expanduser().resolve(strict=False)
        self._explicit_templates[cleaned] = resolved
        return resolved

    def available_template_ids(self) -> tuple[str, ...]:
        """Return sorted template IDs discovered on disk plus explicitly registered IDs."""
        discovered: set[str] = set(self._explicit_templates)
        if self._templates_dir.is_dir():
            for entry in self._templates_dir.iterdir():
                if (
                    entry.is_file()
                    and entry.suffix.lower() in _TEMPLATE_EXTENSIONS
                    and not entry.stem.endswith("_mask")
                    and _TEMPLATE_ID_PATTERN.fullmatch(entry.stem)
                ):
                    discovered.add(entry.stem)
        return tuple(sorted(discovered))

    def select_for_gender(self, gender: GenderTarget | None = None) -> str:
        """Return the canonical template ID matching ``gender``."""
        if gender == GenderTarget.KIDS:
            if "kids_minimal_01" in self.available_template_ids():
                return "kids_minimal_01"
            raise ModelTemplateError(
                "KIDS virtual try-on requires vton_templates/kids_minimal_01.jpg"
            )
        if gender == GenderTarget.WOMEN:
            return "womens_minimal_01"
        if gender == GenderTarget.UNISEX and "unisex_minimal_01" in self.available_template_ids():
            return "unisex_minimal_01"
        return DEFAULT_VTON_TEMPLATE_ID

    def resolve(self, template_id: str, *, must_exist: bool = True) -> Path:
        """Resolve ``template_id`` to its local image path and validate image integrity."""
        cleaned = self._validate_template_id(template_id)
        explicit = self._explicit_templates.get(cleaned)
        if explicit is not None:
            return (
                validate_template_path(explicit, template_id=cleaned)
                if must_exist
                else explicit
            )

        candidates = [self._templates_dir / f"{cleaned}{ext}" for ext in _TEMPLATE_EXTENSIONS]
        for candidate in candidates:
            if candidate.is_file():
                return (
                    validate_template_path(candidate, template_id=cleaned)
                    if must_exist
                    else candidate
                )

        default_candidate = candidates[0]
        if not must_exist:
            return default_candidate
        raise ModelTemplateNotFoundError(
            f"VTON model template {cleaned!r} not found under {self._templates_dir} "
            f"(checked {', '.join(ext for ext in _TEMPLATE_EXTENSIONS)})"
        )

    def validate(self, template_id: str) -> Path:
        """Resolve and strictly validate ``template_id``."""
        return self.resolve(template_id, must_exist=True)

    @classmethod
    def seed_minimal_templates(
        cls,
        templates_dir: str | Path,
        *,
        template_ids: Sequence[str] = KNOWN_VTON_TEMPLATE_IDS,
        size: tuple[int, int] = DEFAULT_CATVTON_IMAGE_SIZE,
    ) -> ModelTemplateRegistry:
        """Create deterministic local studio mannequin templates for tests or initial setup."""
        width, height = size
        if width < _MIN_TEMPLATE_DIMENSION or height < _MIN_TEMPLATE_DIMENSION:
            raise ValueError(
                f"Template size must be >= {_MIN_TEMPLATE_DIMENSION}x{_MIN_TEMPLATE_DIMENSION}, "
                f"got {width}x{height}"
            )
        root = Path(templates_dir).expanduser().resolve(strict=False)
        root.mkdir(parents=True, exist_ok=True)
        registry = cls(templates_dir=root)
        for index, raw_id in enumerate(template_ids):
            cleaned = cls._validate_template_id(raw_id)
            target_path = root / f"{cleaned}.jpg"
            backdrop_rgb = (244 - (index % 3) * 4, 245 - (index % 3) * 3, 247)
            silhouette_rgb = (188, 192, 198) if "mens" in cleaned else (196, 190, 196)
            canvas = Image.new("RGB", (width, height), backdrop_rgb)
            draw = ImageDraw.Draw(canvas)
            torso_box = (
                int(width * 0.24),
                int(height * 0.16),
                int(width * 0.76),
                int(height * 0.88),
            )
            draw.rounded_rectangle(
                torso_box,
                radius=max(8, min(width, height) // 16),
                fill=silhouette_rgb,
            )
            canvas.save(target_path, format="JPEG", quality=92)
            registry.register(cleaned, target_path)
        return registry


@runtime_checkable
class VtonBackend(Protocol):
    """Runtime-decoupled CatVTON inference contract enabling download-free deterministic tests."""

    def load(self) -> None:
        """Load CatVTON model weights onto the target device."""
        ...

    def unload(self) -> None:
        """Unload CatVTON model weights and release device references."""
        ...

    def generate_tryon(
        self,
        garment_image: Image.Image,
        model_template_path: Path,
        garment_part: str,
    ) -> Image.Image:
        """Generate a virtual try-on RGB image for ``garment_image`` on ``model_template_path``."""
        ...


def _build_region_inpaint_mask(size: tuple[int, int], garment_part: str) -> Image.Image:
    """Create a deterministic binary inpainting mask for ``upper``, ``lower``, or ``overall``."""
    width, height = size
    mask = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask)
    if garment_part == GarmentPart.LOWER.value:
        box = (int(width * 0.18), int(height * 0.50), int(width * 0.82), int(height * 0.95))
    elif garment_part == GarmentPart.OVERALL.value:
        box = (int(width * 0.14), int(height * 0.15), int(width * 0.86), int(height * 0.95))
    else:
        box = (int(width * 0.14), int(height * 0.15), int(width * 0.86), int(height * 0.62))
    draw.rectangle(box, fill=255)
    return mask


def _resolve_companion_mask(
    model_template_path: Path,
    size: tuple[int, int],
    garment_part: str,
) -> Image.Image:
    """Load an optional ``<stem>_<part>_mask.png`` / ``<stem>_mask.png`` or synthesize one."""
    stem = model_template_path.stem
    parent = model_template_path.parent
    for candidate_name in (f"{stem}_{garment_part}_mask.png", f"{stem}_mask.png"):
        candidate = parent / candidate_name
        if candidate.is_file():
            with Image.open(candidate) as opened:
                oriented = ImageOps.exif_transpose(opened)
                return oriented.convert("L").resize(size, Image.Resampling.NEAREST)
    return _build_region_inpaint_mask(size, garment_part)


def _build_upper_template_garment_mask(rgb: Image.Image) -> Image.Image:
    """Detect only bright shirt/arm pixels in the fixed template's upper-body window."""
    import numpy as np

    width, height = rgb.size
    rgb_array = np.asarray(rgb, dtype=np.uint8)
    # Sample the outer image border as the studio background. The mannequin's white
    # shirt is brighter than the light-gray backdrop; limiting the color test to the
    # upper-body window avoids accidentally selecting the pale background elsewhere.
    border_samples = np.concatenate(
        (rgb_array[0], rgb_array[-1], rgb_array[:, 0], rgb_array[:, -1]), axis=0
    ).astype(np.float32)
    background_level = float(np.median(border_samples.mean(axis=1)))
    upper_pixels = rgb_array.astype(np.float32)
    brightness = upper_pixels.mean(axis=2)
    saturation = upper_pixels.max(axis=2) - upper_pixels.min(axis=2)
    white_shirt = (brightness >= max(215.0, background_level + 8.0)) & (
        saturation <= 38.0
    )

    left, right = round(width * 0.16), round(width * 0.84)
    top, bottom = round(height * 0.14), round(height * 0.62)
    detected = np.zeros((height, width), dtype=np.uint8)
    detected[top:bottom, left:right] = white_shirt[top:bottom, left:right].astype(
        np.uint8
    ) * 255
    # A small expansion covers antialiased shirt edges, while blur keeps the inpaint
    # transition soft without growing the mask into large shoulder-wing polygons.
    return (
        Image.fromarray(detected, mode="L")
        .filter(ImageFilter.MaxFilter(5))
        .filter(ImageFilter.GaussianBlur(radius=2.0))
    )


def _build_template_garment_mask(person: Image.Image, garment_part: str) -> Image.Image:
    """Build a clean, binary clothing mask for the fixed studio mannequin templates.

    The standard template has a white shirt and charcoal trousers against a near-white
    background. Restricting the color tests to the expected torso/leg silhouette avoids
    including the background even when the shirt itself is white.
    """
    width, height = person.size
    rgb = person.convert("RGB")
    mask = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask)

    if garment_part == GarmentPart.LOWER.value:
        points = [
            (0.30, 0.48), (0.70, 0.48), (0.74, 0.62), (0.68, 0.96),
            (0.53, 0.96), (0.50, 0.69), (0.47, 0.96), (0.32, 0.96),
            (0.26, 0.62),
        ]
        bounds = (0.24, 0.46, 0.76, 0.98)
        wanted = "dark"
    elif garment_part == GarmentPart.OVERALL.value:
        points = [
            (0.31, 0.15), (0.69, 0.15), (0.78, 0.24), (0.73, 0.53),
            (0.69, 0.62), (0.75, 0.96), (0.54, 0.96), (0.50, 0.67),
            (0.46, 0.96), (0.25, 0.96), (0.31, 0.62), (0.27, 0.53),
            (0.22, 0.24),
        ]
        bounds = (0.20, 0.14, 0.80, 0.98)
        wanted = "all"
    elif garment_part == GarmentPart.UPPER.value:
        return _build_upper_template_garment_mask(rgb)
    else:
        points = [
            (0.32, 0.15), (0.68, 0.15), (0.77, 0.23), (0.84, 0.43),
            (0.72, 0.49), (0.67, 0.35), (0.68, 0.61), (0.32, 0.61),
            (0.33, 0.35), (0.28, 0.49), (0.16, 0.43), (0.23, 0.23),
        ]
        bounds = (0.15, 0.14, 0.85, 0.64)
        wanted = "light"

    draw.polygon([(round(x * width), round(y * height)) for x, y in points], fill=255)
    silhouette = mask.load()
    pixels = rgb.load()
    assert silhouette is not None
    assert pixels is not None
    left, top, right, bottom = (
        round(bounds[0] * width), round(bounds[1] * height),
        round(bounds[2] * width), round(bounds[3] * height),
    )
    for y in range(top, min(bottom, height)):
        for x in range(left, min(right, width)):
            if not silhouette[x, y]:
                continue
            red, green, blue = cast(tuple[int, int, int], pixels[x, y])
            brightness = (red + green + blue) / 3
            saturation = max(red, green, blue) - min(red, green, blue)
            if wanted == "dark" and brightness > 145:
                silhouette[x, y] = 0
            elif wanted == "light" and (brightness < 150 or saturation > 90):
                silhouette[x, y] = 0
    return mask


def _segment_garment_image(image: Image.Image) -> tuple[Image.Image, Image.Image]:
    """Estimate a garment foreground mask from the image border and retain its real outline.

    Flat studio backgrounds are flood-background-like; pixels substantially different from
    the median border color become garment foreground. If the image has no separable border
    (for example, a white garment on white), use the full image rather than erase the garment.
    """
    import numpy as np

    rgba = image.convert("RGBA")
    rgb = rgba.convert("RGB")
    height, width = rgb.height, rgb.width
    alpha = rgba.getchannel("A")
    alpha_min, _alpha_max = cast(tuple[int, int], alpha.getextrema())
    if alpha_min < 255:
        foreground = np.asarray(alpha, dtype=np.uint8) >= 128
    else:
        pixels = np.asarray(rgb, dtype=np.int16)
        border = np.concatenate(
            (pixels[0], pixels[-1], pixels[:, 0], pixels[:, -1]), axis=0
        )
        background = np.median(border, axis=0)
        distance = np.sqrt(np.sum((pixels - background) ** 2, axis=2))
        threshold = max(22.0, float(np.percentile(distance, 72)) * 0.42)
        foreground = distance > threshold

    # Ignore tiny camera noise; preserving disconnected patterned pieces is intentional.
    if float(foreground.mean()) < 0.025 or float(foreground.mean()) > 0.96:
        foreground[:, :] = True
    mask = Image.fromarray((foreground.astype(np.uint8) * 255), mode="L")
    mask = mask.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(3))
    bbox = mask.getbbox()
    if bbox is None:
        mask = Image.new("L", rgb.size, 255)
        bbox = (0, 0, width, height)
    return rgb.crop(bbox), mask.crop(bbox)


class SkipAttnProcessor:
    """Identity processor used to disable text cross-attention in CatVTON's UNet."""

    def __call__(self, _attn: Any, hidden_states: Any, *args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        return hidden_states


class LazyCatVtonBackend:
    """Lazy BF16 CatVTON loader using only self-attention weights from the CatVTON repo."""

    def __init__(
        self,
        base_model_id: str = DEFAULT_CATVTON_BASE_MODEL,
        *,
        attn_repo_id: str = DEFAULT_CATVTON_HF_REPO,
        attention_subfolder: str = DEFAULT_CATVTON_ATTENTION_SUBFOLDER,
        device: str = "cuda",
        use_bf16: bool = True,
        target_size: tuple[int, int] = DEFAULT_CATVTON_IMAGE_SIZE,
        num_inference_steps: int = 30,
        guidance_scale: float = 2.5,
        seed: int = 42,
        local_files_only: bool = False,
        torch_module: Any | None = None,
        diffusers_module: Any | None = None,
        pipeline_loader: Callable[..., Any] | None = None,
    ) -> None:
        if not base_model_id.strip():
            raise ValueError("base_model_id must be non-empty")
        if not attn_repo_id.strip():
            raise ValueError("attn_repo_id must be non-empty")
        if not attention_subfolder.strip():
            raise ValueError("attention_subfolder must be non-empty")
        if target_size[0] < 64 or target_size[1] < 64:
            raise ValueError(f"target_size must be >= 64x64, got {target_size}")
        if num_inference_steps < 1:
            raise ValueError(f"num_inference_steps must be >= 1, got {num_inference_steps}")
        if guidance_scale < 0.0:
            raise ValueError(f"guidance_scale must be >= 0.0, got {guidance_scale}")

        self._base_model_id = base_model_id.strip()
        self._attn_repo_id = attn_repo_id.strip()
        self._attention_subfolder = attention_subfolder.strip().strip("/\\")
        self._device = device.strip() or "cuda"
        self._use_bf16 = bool(use_bf16)
        self._target_size = target_size
        self._num_inference_steps = int(num_inference_steps)
        self._guidance_scale = float(guidance_scale)
        self._seed = int(seed)
        self._local_files_only = bool(local_files_only)

        self._injected_torch = torch_module
        self._injected_diffusers = diffusers_module
        self._pipeline_loader = pipeline_loader

        self._torch: Any | None = None
        self._dtype: Any | None = None
        self._pipeline: Any | None = None
        self._loaded = False

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def active_dtype(self) -> Any | None:
        """Resolved torch dtype (``torch.bfloat16`` by default) while loaded."""
        return self._dtype

    def _resolve_cache_dir(self) -> str | None:
        for env_key in ("HUGGINGFACE_HUB_CACHE", "HF_HOME"):
            value = os.environ.get(env_key, "").strip()
            if value:
                return value
        return None

    def _resolve_attention_weights(self, snapshot: Path) -> Path:
        """Prefer CatVTON's mix checkpoint, then the official VITON-HD fallback."""
        preferred_paths = (
            snapshot / "mix-48k-1024" / "attention" / "model.safetensors",
            snapshot / "vitonhd-16k-512" / "attention" / "model.safetensors",
            snapshot / self._attention_subfolder / "attention" / "model.safetensors",
            snapshot / "attention" / "model.safetensors",
        )
        for preferred in preferred_paths:
            if preferred.is_file():
                return preferred

        direct_candidates = sorted((snapshot / "attention").glob("*.safetensors"))
        if direct_candidates:
            return direct_candidates[0]

        candidates = sorted(
            path
            for path in snapshot.rglob("*.safetensors")
            if path.parent.name.casefold() == "attention"
        )
        if candidates:
            model_files = [path for path in candidates if path.name == "model.safetensors"]
            return model_files[0] if model_files else candidates[0]
        raise GpuError(
            "CatVTON snapshot contains no attention/*.safetensors checkpoint "
            f"(including dataset subfolders): {snapshot}"
        )

    @staticmethod
    def _disable_cross_attention(unet: Any) -> None:
        """Replace every text cross-attention processor with CatVTON's identity processor."""
        processors = getattr(unet, "attn_processors", None)
        set_attn_processor = getattr(unet, "set_attn_processor", None)
        if not isinstance(processors, Mapping) or not callable(set_attn_processor):
            raise GpuError("Loaded inpainting UNet cannot replace named attention processors")

        updated = dict(processors)
        cross_attention_names = [
            name for name in updated if name.endswith(".attn2.processor")
        ]
        if not cross_attention_names:
            raise GpuError("Loaded inpainting UNet exposes no attn2 cross-attention processors")
        for name in cross_attention_names:
            updated[name] = SkipAttnProcessor()
        set_attn_processor(updated)

    @staticmethod
    def _load_attention_state_dict(unet: Any, attention_weights: Path) -> None:
        """Apply CatVTON's numbered self-attention state dict to the matching UNet layers."""
        try:
            safe_torch = importlib.import_module("safetensors.torch")
            state = safe_torch.load_file(str(attention_weights), device="cpu")
        except Exception as exc:
            raise GpuError(
                f"Unable to read CatVTON attention weights {attention_weights}: {exc}"
            ) from exc

        processors = getattr(unet, "attn_processors", None)
        get_submodule = getattr(unet, "get_submodule", None)
        if not isinstance(processors, Mapping) or not callable(get_submodule):
            raise GpuError("Loaded inpainting UNet cannot expose named attention processor layers")

        attention_modules = [
            name.removesuffix(".processor")
            for name in processors
            if name.endswith(".attn1.processor")
        ]
        indexed_weights: dict[int, dict[str, Any]] = {}
        for key, tensor in state.items():
            prefix, separator, parameter_name = key.partition(".")
            if not separator or not prefix.isdecimal():
                raise GpuError(
                    "Unsupported CatVTON attention state_dict key; expected numeric module "
                    f"prefixes such as '0.to_q.weight', got {key!r}"
                )
            indexed_weights.setdefault(int(prefix), {})[parameter_name] = tensor

        if len(indexed_weights) != len(attention_modules):
            raise GpuError(
                "CatVTON attention checkpoint has a different number of self-attention layers "
                f"than the base UNet ({len(indexed_weights)} checkpoint layers, "
                f"{len(attention_modules)} UNet layers)"
            )

        expected_parameters = {
            "to_q.weight",
            "to_k.weight",
            "to_v.weight",
            "to_out.0.weight",
            "to_out.0.bias",
        }
        for checkpoint_index, module_name in zip(
            sorted(indexed_weights), attention_modules, strict=True
        ):
            weights = indexed_weights[checkpoint_index]
            if set(weights) != expected_parameters:
                raise GpuError(
                    f"Unexpected CatVTON attention keys for module {checkpoint_index}: "
                    f"expected {sorted(expected_parameters)}, got {sorted(weights)}"
                )
            module = get_submodule(module_name)
            module_state = module.state_dict()
            for parameter_name, tensor in weights.items():
                target = module_state.get(parameter_name)
                if target is None or tuple(target.shape) != tuple(tensor.shape):
                    actual_shape = tuple(target.shape) if target is not None else None
                    raise GpuError(
                        f"CatVTON attention key {checkpoint_index}.{parameter_name} does not "
                        f"match UNet layer {module_name} (checkpoint={tuple(tensor.shape)}, "
                        f"UNet={actual_shape})"
                    )
            try:
                result = module.load_state_dict(weights, strict=False)
            except Exception as exc:
                raise GpuError(
                    f"Failed to load CatVTON attention module {checkpoint_index} into "
                    f"UNet layer {module_name}: {exc}"
                ) from exc
            if result.unexpected_keys:
                raise GpuError(
                    f"Unexpected CatVTON attention keys for UNet layer {module_name}: "
                    f"{result.unexpected_keys}"
                )

    def load(self) -> None:
        """Load SD-inpainting base weights and CatVTON self-attention processors lazily."""
        if self._loaded and self._pipeline is not None:
            return

        if self._injected_torch is not None:
            torch_mod = self._injected_torch
        else:
            try:
                torch_mod = importlib.import_module("torch")
            except ImportError as exc:
                raise GpuError(
                    "CatVTON virtual try-on requires optional 'torch' (cu128+)"
                ) from exc

        if self._device.startswith("cuda"):
            cuda_mod = getattr(torch_mod, "cuda", None)
            if cuda_mod is None or not bool(cuda_mod.is_available()):
                raise GpuError(
                    f"CatVTON requires an active CUDA device for device={self._device!r}"
                )

        bf16_dtype = getattr(torch_mod, "bfloat16", None)
        fp16_dtype = getattr(torch_mod, "float16", None)
        dtype = bf16_dtype if (self._use_bf16 and bf16_dtype is not None) else fp16_dtype
        cache_dir = self._resolve_cache_dir()

        try:
            if self._pipeline_loader is not None:
                pipeline = self._pipeline_loader(
                    base_model_id=self._base_model_id,
                    attn_repo_id=self._attn_repo_id,
                    torch_dtype=dtype,
                    device=self._device,
                    cache_dir=cache_dir,
                    local_files_only=self._local_files_only,
                )
            else:
                if self._injected_diffusers is not None:
                    diffusers_mod = self._injected_diffusers
                else:
                    try:
                        diffusers_mod = importlib.import_module("diffusers")
                    except ImportError as exc:
                        raise GpuError(
                            "CatVTON virtual try-on requires optional 'diffusers'"
                        ) from exc

                pipeline_cls = getattr(diffusers_mod, "StableDiffusionInpaintPipeline", None)
                if pipeline_cls is None:
                    raise GpuError("diffusers.StableDiffusionInpaintPipeline is unavailable")
                hub = importlib.import_module("huggingface_hub")
                snapshot_download = getattr(hub, "snapshot_download", None)
                if not callable(snapshot_download):
                    raise GpuError("huggingface_hub.snapshot_download is unavailable")
                snapshot = Path(
                    snapshot_download(
                        repo_id=self._attn_repo_id,
                        cache_dir=cache_dir,
                        local_files_only=self._local_files_only,
                    )
                )
                attention_weights = self._resolve_attention_weights(snapshot)
                pipeline = pipeline_cls.from_pretrained(
                    self._base_model_id,
                    torch_dtype=dtype,
                    cache_dir=cache_dir,
                    local_files_only=self._local_files_only,
                    # The cached runwayml snapshot contains .bin, not safetensors weights.
                    use_safetensors=False,
                )
                unet = getattr(pipeline, "unet", None)
                if unet is None:
                    raise GpuError("Loaded inpainting pipeline does not contain a UNet")
                self._load_attention_state_dict(unet, attention_weights)
                self._disable_cross_attention(unet)
                if hasattr(pipeline, "to"):
                    pipeline = pipeline.to(self._device)
        except Exception as exc:
            if is_cuda_oom_error(exc):
                raise
            if isinstance(exc, GpuError):
                logger.error("CatVTON model load failed: %s", exc)
                raise
            detail = (
                f"Failed to initialize CatVTON base='{self._base_model_id}', "
                f"attention='{self._attn_repo_id}': {type(exc).__name__}: {exc}"
            )
            logger.exception(detail)
            raise GpuError(detail) from exc

        self._torch = torch_mod
        self._dtype = dtype
        self._pipeline = pipeline
        self._loaded = True

    def unload(self) -> None:
        """Drop pipeline references and trigger Python GC prior to CUDA cache flush."""
        self._pipeline = None
        self._dtype = None
        self._torch = None
        self._loaded = False
        gc.collect()

    def generate_tryon(
        self,
        garment_image: Image.Image,
        model_template_path: Path,
        garment_part: str,
    ) -> Image.Image:
        """Run concatenated-person/garment CatVTON denoising and return the person half."""
        normalized_part = normalize_garment_part(garment_part)
        validated_template = validate_template_path(model_template_path)
        if not self._loaded or self._pipeline is None or self._torch is None:
            self.load()
        assert self._pipeline is not None
        assert self._torch is not None

        with Image.open(validated_template) as opened_person:
            person_rgb = ImageOps.exif_transpose(opened_person).convert("RGB").resize(
                self._target_size,
                Image.Resampling.LANCZOS,
            )
        garment_crop, garment_mask = _segment_garment_image(garment_image)
        target_width, target_height = self._target_size
        fitted = ImageOps.contain(
            garment_crop,
            (round(target_width * 0.82), round(target_height * 0.82)),
            Image.Resampling.LANCZOS,
        )
        fitted_size = fitted.size
        garment_crop = fitted
        garment_mask = garment_mask.resize(fitted_size, Image.Resampling.NEAREST)
        garment_rgb = Image.new("RGB", self._target_size, (255, 255, 255))
        cloth_position = (
            (target_width - fitted_size[0]) // 2,
            (target_height - fitted_size[1]) // 2,
        )
        garment_rgb.paste(garment_crop, cloth_position, garment_mask)
        companion_mask_exists = any(
            (validated_template.parent / filename).is_file()
            for filename in (
                f"{validated_template.stem}_{normalized_part}_mask.png",
                f"{validated_template.stem}_mask.png",
            )
        )
        if companion_mask_exists:
            mask_image = _resolve_companion_mask(
                validated_template,
                self._target_size,
                normalized_part,
            ).point(lambda value: 255 if value >= 128 else 0)
        else:
            mask_image = _build_template_garment_mask(person_rgb, normalized_part)

        generator: Any | None = None
        generator_cls = getattr(self._torch, "Generator", None)
        if callable(generator_cls):
            gen_inst = generator_cls(device=self._device)
            if hasattr(gen_inst, "manual_seed"):
                generator = gen_inst.manual_seed(self._seed)

        inference_ctx_factory = getattr(self._torch, "inference_mode", None)
        inference_context = (
            inference_ctx_factory() if callable(inference_ctx_factory) else nullcontext()
        )
        if hasattr(self._pipeline, "unet"):
            with inference_context:
                return self._run_catvton_denoising(
                    person_rgb,
                    garment_rgb,
                    mask_image,
                    generator=generator,
                )

        # Keep a lightweight callable-loader seam for deterministic tests and embedders.
        # Supplying both prompts also prevents Diffusers' "Provide either prompt or prompt_embeds"
        # ValueError when that seam wraps a StableDiffusionInpaintPipeline.
        call_kwargs: dict[str, Any] = {
            "image": person_rgb,
            "condition_image": garment_rgb,
            "mask_image": mask_image,
            "garment_part": normalized_part,
            "prompt": "a person wearing the provided garment",
            "negative_prompt": "low quality, blurry, malformed clothing",
            "num_inference_steps": self._num_inference_steps,
            "guidance_scale": self._guidance_scale,
        }
        if generator is not None:
            call_kwargs["generator"] = generator
        with inference_context:
            raw_output = self._pipeline(**call_kwargs)

        if isinstance(raw_output, Image.Image):
            return raw_output.convert("RGB")
        images_attr = getattr(raw_output, "images", None)
        if isinstance(images_attr, Sequence) and images_attr:
            first = images_attr[0]
            if isinstance(first, Image.Image):
                return first.convert("RGB")
        if isinstance(raw_output, Sequence) and raw_output:
            first_seq = raw_output[0]
            if isinstance(first_seq, Image.Image):
                return first_seq.convert("RGB")
        raise GpuError(
            f"CatVTON pipeline returned unexpected output type: {type(raw_output).__name__}"
        )

    def _run_catvton_denoising(
        self,
        person_image: Image.Image,
        garment_image: Image.Image,
        person_mask: Image.Image,
        *,
        generator: Any | None,
    ) -> Image.Image:
        """Encode [person | garment], apply CFG through the inpainting UNet, decode person."""
        assert self._pipeline is not None
        assert self._torch is not None
        torch_mod = self._torch
        pipeline = self._pipeline
        unet = pipeline.unet
        vae = pipeline.vae
        scheduler = pipeline.scheduler
        width, height = self._target_size
        person_tensor = self._pil_to_tensor(person_image, normalize=True)
        garment_tensor = self._pil_to_tensor(garment_image, normalize=True)
        mask_tensor = self._pil_to_tensor(person_mask, normalize=False)
        dtype = self._dtype or getattr(torch_mod, "float16", None)
        person_tensor = person_tensor.to(device=self._device, dtype=dtype)
        garment_tensor = garment_tensor.to(device=self._device, dtype=dtype)
        mask_tensor = mask_tensor.to(device=self._device, dtype=dtype)
        masked_person = person_tensor * (1 - mask_tensor)
        concat_image = torch_mod.cat((masked_person, garment_tensor), dim=-1)
        concat_mask = torch_mod.cat((mask_tensor, torch_mod.zeros_like(mask_tensor)), dim=-1)
        # A neutral-gray garment side maps to zero in the normalized image domain and
        # provides unconditional CFG with the same person/mask but no garment evidence.
        unconditional_image = torch_mod.cat(
            (masked_person, torch_mod.zeros_like(garment_tensor)), dim=-1
        )
        vae_scaling = float(getattr(getattr(vae, "config", None), "scaling_factor", 0.18215))
        masked_latents = self._sample_latents(
            vae.encode(concat_image).latent_dist, generator
        ) * vae_scaling
        unconditional_masked_latents = self._sample_latents(
            vae.encode(unconditional_image).latent_dist, generator
        ) * vae_scaling
        mask_latents = torch_mod.nn.functional.interpolate(
            concat_mask,
            size=tuple(int(value) for value in masked_latents.shape[-2:]),
            mode="nearest",
        )
        scheduler.set_timesteps(self._num_inference_steps, device=self._device)
        latents = torch_mod.randn(
            masked_latents.shape,
            generator=generator,
            device=self._device,
            dtype=dtype,
        ) * float(getattr(scheduler, "init_noise_sigma", 1.0))

        for timestep in scheduler.timesteps:
            model_latents = torch_mod.cat((latents, latents), dim=0)
            model_latents = scheduler.scale_model_input(model_latents, timestep)
            model_mask = torch_mod.cat((mask_latents, mask_latents), dim=0)
            model_masked = torch_mod.cat(
                (unconditional_masked_latents, masked_latents), dim=0
            )
            model_input = torch_mod.cat((model_latents, model_mask, model_masked), dim=1)
            prediction = unet(
                model_input,
                timestep,
                encoder_hidden_states=None,
            ).sample
            unconditional, conditional = prediction.chunk(2)
            guided = unconditional + self._guidance_scale * (conditional - unconditional)
            latents = scheduler.step(guided, timestep, latents).prev_sample

        person_latents = latents[:, :, :, : latents.shape[-1] // 2] / vae_scaling
        decoded = vae.decode(person_latents).sample
        decoded = (decoded / 2 + 0.5).clamp(0, 1)
        output_array = (
            decoded[0]
            .permute(1, 2, 0)
            .mul(255)
            .round()
            .to(dtype=torch_mod.uint8)
            .cpu()
            .numpy()
        )
        return Image.fromarray(output_array).convert("RGB").resize(
            self._target_size,
            Image.Resampling.LANCZOS,
        )

    def _pil_to_tensor(self, image: Image.Image, *, normalize: bool) -> Any:
        assert self._torch is not None
        channels = 1 if image.mode == "L" else 3
        tensor = self._torch.frombuffer(
            bytearray(image.tobytes()),
            dtype=self._torch.uint8,
        ).reshape(image.height, image.width, channels)
        tensor = tensor.permute(2, 0, 1).unsqueeze(0).to(dtype=self._torch.float32)
        tensor = tensor / 255.0
        return tensor * 2 - 1 if normalize else tensor

    @staticmethod
    def _sample_latents(distribution: Any, generator: Any | None) -> Any:
        try:
            return distribution.sample(generator=generator)
        except TypeError:
            return distribution.sample()

    def _encode_prompt(self, prompt: str) -> Any:
        """Encode both positive and negative text so CFG never relies on absent prompt input."""
        assert self._pipeline is not None
        assert self._torch is not None
        tokenizer = self._pipeline.tokenizer
        tokens = tokenizer(
            prompt,
            padding="max_length",
            max_length=tokenizer.model_max_length,
            truncation=True,
            return_tensors="pt",
        )
        encoded = self._pipeline.text_encoder(tokens.input_ids.to(self._device))
        hidden = getattr(encoded, "last_hidden_state", None)
        if hidden is None:
            hidden = encoded[0]
        dtype = self._dtype or getattr(self._torch, "float16", None)
        return hidden.to(device=self._device, dtype=dtype)


def _clean_garment_stem(source_path: Path, *, fallback_stem: str) -> str:
    stem = source_path.stem.strip() or fallback_stem.strip() or "item"
    if stem.casefold().startswith(VTON_FILENAME_PREFIX):
        stem = stem[len(VTON_FILENAME_PREFIX) :].lstrip(" _-") or fallback_stem.strip() or "item"
    if stem.casefold().endswith(_STUDIO_SUFFIX):
        stem = stem[: -len(_STUDIO_SUFFIX)].rstrip(" _-") or fallback_stem.strip() or "item"
    return stem


def build_vton_output_filename(source_path: Path, *, fallback_stem: str = "item") -> str:
    """Build a collision-safe ``vton_<stem>.jpg`` filename distinct from Tier-B studio cuts."""
    clean_stem = _clean_garment_stem(source_path, fallback_stem=fallback_stem)
    return f"{VTON_FILENAME_PREFIX}{clean_stem}.jpg"


def _norm_abs(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


class CatVTONPlugin:
    """Tier-C optional virtual model try-on plugin (``vton_catvton``, ~9.5 GB VRAM).

    Implements both :class:`~nnos.gpu.worker.StudioPlugin` and
    :class:`~nnos.gpu.vram_orchestrator.GpuModelHandle`.
    """

    def __init__(
        self,
        backend: VtonBackend | None = None,
        *,
        vton_backend: VtonBackend | None = None,
        template_registry: ModelTemplateRegistry | None = None,
        output_dir: str | Path | None = None,
        model_id: str = CATVTON_PLUGIN_ID,
        estimated_vram_mb: int = CATVTON_ESTIMATED_VRAM_MB,
        release_after_batch: bool = True,
        jpeg_quality: int = _DEFAULT_JPEG_QUALITY,
        tier: GPUTier = GPUTier.TIER_C_VTON,
    ) -> None:
        if not model_id.strip():
            raise ValueError("model_id must be non-empty")
        if estimated_vram_mb < 0:
            raise ValueError(f"estimated_vram_mb must be >= 0, got {estimated_vram_mb}")
        if tier not in {
            GPUTier.NONE,
            GPUTier.TIER_A_PERCEPTION,
            GPUTier.TIER_B_STUDIO,
            GPUTier.TIER_C_VTON,
        }:
            raise ValueError(f"Unsupported VTON tier: {tier}")
        if not (1 <= jpeg_quality <= 100):
            raise ValueError(f"jpeg_quality must be in [1, 100], got {jpeg_quality}")
        if backend is not None and vton_backend is not None:
            raise ValueError("Pass either 'backend' or 'vton_backend', not both")

        resolved_backend = backend if backend is not None else vton_backend
        self._backend: VtonBackend = (
            resolved_backend if resolved_backend is not None else LazyCatVtonBackend()
        )
        self._template_registry = (
            template_registry if template_registry is not None else ModelTemplateRegistry()
        )
        self._output_dir = Path(output_dir) if output_dir is not None else None
        self._model_id = model_id.strip()
        self._estimated_vram_mb = int(estimated_vram_mb)
        self._release_after_batch = bool(release_after_batch)
        self._jpeg_quality = int(jpeg_quality)
        self._tier = tier
        self._loaded = False

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def plugin_id(self) -> str:
        return CATVTON_PLUGIN_ID

    @property
    def tier(self) -> GPUTier:
        return self._tier

    @property
    def required_tier(self) -> GPUTier:
        """Explicit requirement (Tier C for local CatVTON, ``NONE`` for remote backends)."""
        return self._tier

    @property
    def media_role(self) -> MediaRole:
        return MediaRole.STUDIO_VTON

    @property
    def estimated_vram_mb(self) -> int:
        return self._estimated_vram_mb

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def output_dir(self) -> Path | None:
        return self._output_dir

    @property
    def release_after_batch(self) -> bool:
        return self._release_after_batch

    @property
    def template_registry(self) -> ModelTemplateRegistry:
        return self._template_registry

    def load(self) -> None:
        """Load the underlying :class:`VtonBackend`, cleaning up partial state if load fails."""
        if self._loaded:
            return
        try:
            self._backend.load()
        except BaseException:
            try:
                self._backend.unload()
            except Exception:
                logger.exception("Secondary error unloading VTON backend after failed load()")
            self._loaded = False
            raise
        self._loaded = True

    def unload(self) -> None:
        """Unload the underlying :class:`VtonBackend` and release Tier-C references."""
        if not self._loaded:
            return
        try:
            self._backend.unload()
        finally:
            self._loaded = False

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()

    def _open_garment_source(self, path: Path) -> Image.Image:
        if not path.is_file():
            raise FileNotFoundError(f"VTON garment source image not found: {path}")
        try:
            with Image.open(path) as opened:
                oriented = ImageOps.exif_transpose(opened)
                return oriented.convert("RGB").copy()
        except OSError as exc:
            raise ValueError(f"VTON garment source image is unreadable: {path}") from exc

    def _resolve_template(self, spec: StudioRenderSpec) -> tuple[Path, str]:
        if spec.person_reference_path is not None:
            validated = validate_template_path(spec.person_reference_path)
            return validated, validated.stem

        raw_gender = spec.extra_options.get("gender_target")
        template_id = spec.model_template_id.strip()
        if isinstance(raw_gender, GenderTarget) and template_id == DEFAULT_VTON_TEMPLATE_ID:
            template_id = self._template_registry.select_for_gender(raw_gender)
        resolved = self._template_registry.resolve(template_id, must_exist=True)
        return resolved, template_id

    def _resolve_output_path(
        self,
        spec: StudioRenderSpec,
        *,
        protected_paths: Sequence[Path] = (),
    ) -> Path:
        target_dir: Path | None = (
            spec.output_dir if spec.output_dir is not None else self._output_dir
        )
        filename = build_vton_output_filename(spec.source_image_path, fallback_stem=spec.sku_id)

        if target_dir is not None:
            output_path = target_dir / filename
        else:
            candidate = spec.output_image_path
            if candidate.stem.casefold().startswith(VTON_FILENAME_PREFIX):
                output_path = candidate.with_suffix(".jpg")
            else:
                output_path = candidate.parent / filename

        forbidden = {_norm_abs(spec.source_image_path)} | {_norm_abs(p) for p in protected_paths}
        if _norm_abs(output_path) in forbidden:
            raise GpuError(
                f"Refusing to overwrite protected studio/source image with VTON output: "
                f"{output_path}"
            )
        return output_path

    def _render_loaded_to_disk(
        self,
        spec: StudioRenderSpec,
        *,
        output_path: Path,
        template_path: Path,
    ) -> StudioRenderResult:
        started_ns = time.perf_counter_ns()
        garment_image = self._open_garment_source(spec.source_image_path)
        garment_part = infer_garment_part(
            spec.garment_category,
            explicit_part=spec.garment_part,
        )
        synthesized = self._backend.generate_tryon(
            garment_image,
            template_path,
            garment_part,
        )
        if not isinstance(synthesized, Image.Image):
            raise GpuError(
                f"VtonBackend.generate_tryon must return PIL.Image.Image, "
                f"got {type(synthesized).__name__}"
            )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = output_path.with_name(f".{output_path.stem}.{uuid.uuid4().hex}.tmp.jpg")
        try:
            synthesized.convert("RGB").save(
                temp_path,
                format="JPEG",
                quality=self._jpeg_quality,
                optimize=True,
            )
            os.replace(temp_path, output_path)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise

        elapsed_ms = max(0, (time.perf_counter_ns() - started_ns) // 1_000_000)
        return StudioRenderResult(
            output_image_path=output_path,
            output_sha256=compute_sha256(output_path),
            media_role=MediaRole.STUDIO_VTON,
            plugin_id=self._model_id,
            tier=self._tier,
            elapsed_ms=elapsed_ms,
        )

    @staticmethod
    def _verify_fallbacks_intact(paths: Sequence[Path]) -> bool:
        return all(path.is_file() and path.stat().st_size > 0 for path in paths)

    def render(self, spec: StudioRenderSpec) -> StudioRenderResult:
        """Render a ``STUDIO_VTON`` try-on JPEG directly on an already-scheduled Tier-C slot."""
        if spec.media_role != MediaRole.STUDIO_VTON:
            raise ValueError(
                f"CatVTONPlugin requires STUDIO_VTON media_role, got {spec.media_role}"
            )
        output_path = self._resolve_output_path(spec)
        self._ensure_loaded()
        template_path, _template_id = self._resolve_template(spec)
        return self._render_loaded_to_disk(
            spec,
            output_path=output_path,
            template_path=template_path,
        )

    def execute_tryon(
        self,
        spec: StudioRenderSpec,
        *,
        orchestrator: VRAMOrchestrator | None = None,
        release_after_batch: bool | None = None,
        protected_paths: Sequence[Path] = (),
    ) -> VtonRenderOutcome:
        """Execute optional Tier-C virtual try-on with exclusive VRAM lease & failure isolation.

        - Returns immediately with ``skipped=True`` if ``not spec.enable_virtual_tryon``.
        - Acquires ``GPUTier.TIER_C_VTON`` via ``orchestrator.load_model(self)`` (evicting Tier A/B,
          flushing CUDA cache, and verifying ``>= 11_000 MB`` free VRAM).
        - Uses ``try ... finally`` to release Tier-C VRAM immediately when ``release_after_batch``
          is ``True`` (default).
        - Traps ``VramInsufficientError``, CUDA OOM, template errors, and backend failures into
          ``VtonRenderOutcome(succeeded=False, fallback_preserved=True, error_detail=...)``.
        - Remote backends configured with ``tier=GPUTier.NONE`` bypass the orchestrator entirely
          because they occupy zero local VRAM.
        """
        existing_fallbacks = tuple(
            path for path in (spec.source_image_path, *protected_paths) if path.exists()
        )
        if not spec.enable_virtual_tryon:
            return VtonRenderOutcome(
                succeeded=False,
                skipped=True,
                fallback_preserved=self._verify_fallbacks_intact(existing_fallbacks),
                render_result=None,
                output_image_path=None,
                template_id=None,
                error_type=None,
                error_detail=None,
                vram_released=False,
            )

        should_release = (
            self._release_after_batch
            if release_after_batch is None
            else bool(release_after_batch)
        )
        resolved_template_id: str | None = None
        rendered_result: StudioRenderResult | None = None
        caught_exc: Exception | None = None
        vram_released = False
        use_orchestrator = orchestrator is not None and self._tier != GPUTier.NONE

        try:
            output_path = self._resolve_output_path(spec, protected_paths=protected_paths)
            if use_orchestrator:
                assert orchestrator is not None
                orchestrator.load_model(self)
            else:
                self._ensure_loaded()

            template_path, resolved_template_id = self._resolve_template(spec)
            rendered_result = self._render_loaded_to_disk(
                spec,
                output_path=output_path,
                template_path=template_path,
            )
            if use_orchestrator and not should_release:
                assert orchestrator is not None
                orchestrator.touch_model(self._model_id)
        except Exception as exc:
            caught_exc = exc
            logger.warning(
                "Optional CatVTON/FASHN try-on failed for sku=%s (%s: %s); "
                "preserving existing original/studio cuts",
                spec.sku_id,
                type(exc).__name__,
                exc,
            )
            if is_cuda_oom_error(exc):
                if use_orchestrator:
                    assert orchestrator is not None
                    try:
                        orchestrator.unload_all()
                        vram_released = True
                    except Exception:
                        logger.exception("Secondary error during Tier-C OOM unload_all()")
                if self._loaded:
                    try:
                        self.unload()
                        vram_released = True
                    except Exception:
                        logger.exception("Secondary error unloading CatVTONPlugin after OOM")
        finally:
            if should_release:
                if use_orchestrator:
                    assert orchestrator is not None
                    if orchestrator.is_model_loaded(self._model_id):
                        orchestrator.unload_model(self._model_id, flush_cache=True)
                        vram_released = True
                    elif self._loaded:
                        self.unload()
                        vram_released = True
                    elif caught_exc is not None:
                        # Tier A/B eviction + cache flush already ran during Tier-C switch attempt.
                        vram_released = True
                elif self._loaded:
                    self.unload()
                    vram_released = True

        fallback_intact = self._verify_fallbacks_intact(existing_fallbacks)
        if caught_exc is not None or rendered_result is None:
            detail = str(caught_exc) if caught_exc is not None else "Unknown VTON failure"
            err_name = type(caught_exc).__name__ if caught_exc is not None else "GpuError"
            return VtonRenderOutcome(
                succeeded=False,
                skipped=False,
                fallback_preserved=fallback_intact,
                render_result=None,
                output_image_path=None,
                template_id=resolved_template_id,
                error_type=err_name,
                error_detail=detail,
                vram_released=vram_released,
            )

        return VtonRenderOutcome(
            succeeded=True,
            skipped=False,
            fallback_preserved=fallback_intact,
            render_result=rendered_result,
            output_image_path=rendered_result.output_image_path,
            template_id=resolved_template_id,
            error_type=None,
            error_detail=None,
            vram_released=vram_released,
        )


__all__ = [
    "CATVTON_ESTIMATED_VRAM_MB",
    "CATVTON_PLUGIN_ID",
    "DEFAULT_CATVTON_BASE_MODEL",
    "DEFAULT_CATVTON_HF_REPO",
    "DEFAULT_CATVTON_IMAGE_SIZE",
    "DEFAULT_VTON_TEMPLATE_ID",
    "KNOWN_VTON_TEMPLATE_IDS",
    "VTON_FILENAME_PREFIX",
    "VTON_TEMPLATES_DIR_ENV",
    "CatVTONPlugin",
    "GarmentPart",
    "LazyCatVtonBackend",
    "ModelTemplateError",
    "ModelTemplateNotFoundError",
    "ModelTemplateRegistry",
    "VtonBackend",
    "VtonRenderOutcome",
    "build_vton_output_filename",
    "default_vton_templates_dir",
    "infer_garment_part",
    "normalize_garment_part",
    "validate_template_path",
]
