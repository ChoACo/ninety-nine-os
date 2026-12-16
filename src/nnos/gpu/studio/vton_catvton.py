"""Tier-C optional virtual try-on plugin and shared CatVTON template/output contracts.

The heavy local Diffusers CatVTON inference path was removed in PR-30.0A. Production try-on
now runs through the injected :class:`~nnos.gpu.studio.vton_fashn_fal.FalFashnVtonBackend`
(a zero-VRAM remote backend) or a deterministic test double implementing :class:`VtonBackend`.

Design guarantees:
1. Model weights are never downloaded or loaded by this module; backends are injected.
2. Entering ``GPUTier.TIER_C_VTON`` (~9.5 GB) through :class:`VRAMOrchestrator` still
   force-evicts Tier A/B models and enforces the Tier-C free-VRAM gate before a backend load.
3. Outputs are always written to ``vton_<stem>.jpg`` via atomic file replacement and are strictly
   forbidden from overwriting raw source captures or existing Tier-B studio shadow JPEGs.
4. ``release_after_batch=True`` (default) uses ``try ... finally`` to unload the backend immediately
   upon completion, and any ``VramInsufficientError`` / CUDA OOM / backend failure is isolated
   into ``VtonRenderOutcome(succeeded=False, fallback_preserved=True, error_detail=...)``.
5. A missing backend fails closed with a clear ``GpuError`` instead of silently downloading
   local CatVTON weights.
"""

from __future__ import annotations

import logging
import os
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol, runtime_checkable

from PIL import Image, ImageDraw, ImageOps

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
    """Optional virtual model try-on plugin (``vton_catvton``) over an injected backend.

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
        self._backend: VtonBackend | None = resolved_backend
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
        """Explicit requirement (Tier C for local execution, ``NONE`` for remote backends)."""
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

    def _require_backend(self) -> VtonBackend:
        if self._backend is None:
            raise GpuError(
                "VTON 백엔드가 구성되지 않았습니다. "
                "CatVTONPlugin(backend=FalFashnVtonBackend(...))로 원격 FASHN 백엔드를 "
                "주입하세요."
            )
        return self._backend

    def load(self) -> None:
        """Load the underlying :class:`VtonBackend`, cleaning up partial state if load fails."""
        if self._loaded:
            return
        backend = self._require_backend()
        try:
            backend.load()
        except BaseException:
            try:
                backend.unload()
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
            self._require_backend().unload()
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
        synthesized = self._require_backend().generate_tryon(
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
    "DEFAULT_CATVTON_IMAGE_SIZE",
    "DEFAULT_VTON_TEMPLATE_ID",
    "KNOWN_VTON_TEMPLATE_IDS",
    "VTON_FILENAME_PREFIX",
    "VTON_TEMPLATES_DIR_ENV",
    "CatVTONPlugin",
    "GarmentPart",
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
