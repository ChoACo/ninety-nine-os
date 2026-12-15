"""Tier-B BiRefNet garment segmentation with a local U2Net CPU fallback (PR-2.3).

Heavy inference runtimes (``rembg``, ``onnxruntime``, ``numpy``) are imported lazily inside
the concrete backends so ``nnos.gpu.studio`` stays importable and fully testable without any
model download. Tests inject a fake :class:`SegmentationBackend` and never touch the network.

Runtime priority:
1. RMBG BiRefNet on CUDA (``onnxruntime-gpu`` ``CUDAExecutionProvider``).
2. Local ``u2net.onnx`` on CPU with optional SHA-256 integrity verification.

The segmenter implements :class:`~nnos.gpu.vram_orchestrator.GpuModelHandle`
(``tier=GPUTier.TIER_B_STUDIO``, ``estimated_vram_mb=2000``) so the
:class:`~nnos.gpu.vram_orchestrator.VRAMOrchestrator` can load/evict it with the rest of
Tier B.
"""

from __future__ import annotations

import gc
import hashlib
import importlib
import logging
import os
import re
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

from PIL import Image, ImageOps

from nnos.gpu.cuda_guard import PROCESS_GPU_LOCK
from nnos.gpu.telemetry import (
    current_process_gpu_allocated_mb,
    is_external_gpu_busy,
    read_system_gpu_metrics,
)
from nnos.gpu.vram_orchestrator import GpuError, GPUTier

logger = logging.getLogger(__name__)

DEFAULT_BIREFNET_MODEL_ID: Final[str] = "birefnet_segmenter"
BIREFNET_ESTIMATED_VRAM_MB: Final[int] = 2_000
DEFAULT_RMBG_MODEL_NAME: Final[str] = "birefnet-general"
DEFAULT_TORCH_BIREFNET_HF_MODEL: Final[str] = "ZhengPeng7/BiRefNet"
DEFAULT_TORCH_BIREFNET_INPUT_SIZE: Final[int] = 1_024
DEFAULT_SEGMENTATION_MAX_EDGE_PX: Final[int] = 1_600
DEFAULT_U2NET_FILENAME: Final[str] = "u2net.onnx"
U2NET_SHA256_ENV: Final[str] = "NNOS_U2NET_SHA256"

_U2NET_INPUT_SIZE: Final[int] = 320
_HASH_CHUNK_SIZE: Final[int] = 1_048_576
_SHA256_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_IMAGENET_MEAN: Final[tuple[float, float, float]] = (0.485, 0.456, 0.406)
_IMAGENET_STD: Final[tuple[float, float, float]] = (0.229, 0.224, 0.225)


class ModelIntegrityError(GpuError):
    """Raised when a local model file does not match its expected SHA-256 digest."""

    def __init__(
        self,
        model_path: str | Path,
        *,
        expected_sha256: str,
        actual_sha256: str,
    ) -> None:
        self.model_path = Path(model_path)
        self.expected_sha256 = expected_sha256
        self.actual_sha256 = actual_sha256
        super().__init__(
            f"Model integrity check failed for {self.model_path}: "
            f"expected sha256={expected_sha256}, got {actual_sha256}"
        )


def compute_sha256(path: str | Path) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of the file at ``path``."""

    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256(path: str | Path, expected_sha256: str) -> str:
    """Verify a model file against ``expected_sha256`` and return the actual digest.

    Raises:
        ValueError: ``expected_sha256`` is not a 64-character hexadecimal digest.
        ModelIntegrityError: The file digest differs from the expected digest.
    """

    normalized = expected_sha256.strip().lower()
    if not _SHA256_PATTERN.fullmatch(normalized):
        raise ValueError(
            f"expected_sha256 must be a 64-character hexadecimal digest, got {expected_sha256!r}"
        )
    actual = compute_sha256(path)
    if actual != normalized:
        raise ModelIntegrityError(
            path,
            expected_sha256=normalized,
            actual_sha256=actual,
        )
    return actual


def default_u2net_model_path() -> Path:
    """Find the local U2Net model in the configured cache or project asset folders."""
    model_cache = os.environ.get("NNOS_MODEL_CACHE_ROOT", "").strip()
    configured_home = os.environ.get("U2NET_HOME", "").strip()
    return resolve_u2net_model_path(
        model_cache_root=Path(model_cache) if model_cache else None,
        configured_home=Path(configured_home) if configured_home else None,
    )


def resolve_u2net_model_path(
    *,
    model_cache_root: str | Path | None = None,
    project_root: str | Path | None = None,
    shell_root: str | Path | None = None,
    configured_home: str | Path | None = None,
) -> Path:
    """Resolve a U2Net candidate, preferring cache then project and sibling assets."""
    root = (
        Path(project_root)
        if project_root is not None
        else Path(__file__).resolve().parents[3]
    )
    cache_root = (
        Path(model_cache_root)
        if model_cache_root is not None
        else Path(os.environ["NNOS_MODEL_CACHE_ROOT"])
        if os.environ.get("NNOS_MODEL_CACHE_ROOT", "").strip()
        else None
    )
    home = (
        Path(configured_home)
        if configured_home is not None
        else Path(os.environ["U2NET_HOME"])
        if os.environ.get("U2NET_HOME", "").strip()
        else None
    )
    primary = (
        home / DEFAULT_U2NET_FILENAME
        if home is not None
        else cache_root / "rembg" / "models" / "u2net" / DEFAULT_U2NET_FILENAME
        if cache_root is not None
        else Path.home() / ".u2net" / DEFAULT_U2NET_FILENAME
    )
    sibling_shell = (
        Path(shell_root)
        if shell_root is not None
        else root.parent / "ninety-nine-shell"
    )
    candidates = (
        primary,
        root / "assets" / "rembg" / "models" / "u2net" / DEFAULT_U2NET_FILENAME,
        sibling_shell / "assets" / "rembg" / "models" / "u2net" / DEFAULT_U2NET_FILENAME,
    )
    return next((candidate for candidate in candidates if candidate.is_file()), primary)


@runtime_checkable
class SegmentationBackend(Protocol):
    """Pure segmentation contract injectable in deterministic, download-free tests."""

    def segment_rgba(self, image: Image.Image) -> Image.Image:
        """Return an RGBA cutout of the dominant garment in ``image``."""
        ...


@runtime_checkable
class LoadableSegmentationBackend(SegmentationBackend, Protocol):
    """Segmentation backend that owns explicit model load/unload lifecycle hooks."""

    def load(self) -> None:
        """Materialize inference weights/runtimes onto the target device."""
        ...

    def unload(self) -> None:
        """Release inference weights/runtimes and any device memory."""
        ...


def _load_backend(backend: SegmentationBackend) -> None:
    if isinstance(backend, LoadableSegmentationBackend):
        backend.load()


def _unload_backend(backend: SegmentationBackend) -> None:
    if not isinstance(backend, LoadableSegmentationBackend):
        return
    try:
        backend.unload()
    except Exception:
        logger.exception("Failed to unload segmentation backend %s", type(backend).__name__)


def _apply_alpha_mask(image: Image.Image, mask: Image.Image) -> Image.Image:
    """Attach ``mask`` as the alpha channel of an RGB image without mutating inputs."""

    rgba = image.convert("RGB").convert("RGBA")
    alpha = mask.convert("L")
    if alpha.size != rgba.size:
        alpha = alpha.resize(rgba.size, Image.Resampling.LANCZOS)
    rgba.putalpha(alpha)
    return rgba


def _normalize_rgba(output: Image.Image, size: tuple[int, int]) -> Image.Image:
    rgba = output.convert("RGBA")
    if rgba.size != size:
        rgba = rgba.resize(size, Image.Resampling.LANCZOS)
    return rgba


def _downscale_for_segmentation(
    image: Image.Image, *, max_edge: int = DEFAULT_SEGMENTATION_MAX_EDGE_PX
) -> Image.Image:
    """Shrink oversized photos before segmentation to avoid wasted CPU post-processing."""
    rgb = image.convert("RGB")
    longest = max(rgb.size)
    if max_edge > 0 and longest > max_edge:
        scale = max_edge / float(longest)
        target = (max(1, int(round(rgb.width * scale))), max(1, int(round(rgb.height * scale))))
        return rgb.resize(target, Image.Resampling.LANCZOS)
    return rgb


class TorchBiRefNetCudaBackend:
    """Native PyTorch CUDA fp16 BiRefNet backend (avoids ONNX CUDA DLL mismatches)."""

    def __init__(
        self,
        model_name: str = DEFAULT_TORCH_BIREFNET_HF_MODEL,
        *,
        input_size: int = DEFAULT_TORCH_BIREFNET_INPUT_SIZE,
        local_files_only: bool = False,
    ) -> None:
        self._model_name = model_name.strip()
        self._input_size = max(256, int(input_size))
        self._local_files_only = bool(local_files_only)
        self._torch: Any | None = None
        self._np: Any | None = None
        self._model: Any | None = None
        self._device = "cuda"

    @property
    def model_name(self) -> str:
        return self._model_name

    def load(self) -> None:
        with PROCESS_GPU_LOCK:
            self._load_locked()

    def _load_locked(self) -> None:
        if self._model is not None:
            return
        try:
            torch_mod = importlib.import_module("torch")
            transformers_mod = importlib.import_module("transformers")
            np_mod = importlib.import_module("numpy")
        except ImportError as exc:
            raise GpuError(
                "PyTorch CUDA BiRefNet requires 'torch', 'transformers', and 'numpy'"
            ) from exc
        if not bool(torch_mod.cuda.is_available()):
            raise GpuError("PyTorch CUDA is unavailable for TorchBiRefNetCudaBackend")
        try:
            model = transformers_mod.AutoModelForImageSegmentation.from_pretrained(
                self._model_name,
                trust_remote_code=True,
                local_files_only=self._local_files_only,
            )
            model.to("cuda")
            model.half()
            model.eval()
        except Exception as exc:
            raise GpuError(
                f"Failed to load PyTorch CUDA BiRefNet '{self._model_name}': {exc}"
            ) from exc
        self._torch = torch_mod
        self._np = np_mod
        self._model = model
        self._device = "cuda"

    def unload(self) -> None:
        with PROCESS_GPU_LOCK:
            self._model = None
            gc.collect()
            if self._torch is not None and bool(self._torch.cuda.is_available()):
                self._torch.cuda.empty_cache()

    def segment_rgba(self, image: Image.Image) -> Image.Image:
        with PROCESS_GPU_LOCK:
            if self._model is None or self._torch is None or self._np is None:
                self._load_locked()
            assert self._model is not None
            assert self._torch is not None
            assert self._np is not None

            torch_mod = self._torch
            np = self._np
            work = _downscale_for_segmentation(image)
            resized = work.resize(
                (self._input_size, self._input_size), Image.Resampling.BILINEAR
            )
            array = np.asarray(resized, dtype=np.float32) / 255.0
            mean = np.asarray(_IMAGENET_MEAN, dtype=np.float32)
            std = np.asarray(_IMAGENET_STD, dtype=np.float32)
            array = (array - mean) / std
            tensor_np = np.ascontiguousarray(np.transpose(array, (2, 0, 1))[np.newaxis, ...])
            tensor = torch_mod.from_numpy(tensor_np).to(self._device, dtype=torch_mod.float16)

            inference_ctx = getattr(torch_mod, "inference_mode", torch_mod.no_grad)
            with inference_ctx():
                outputs = self._model(tensor)
                pred = outputs[-1] if isinstance(outputs, list | tuple) else outputs
                mask_tensor = pred.float().sigmoid().squeeze()
                mask_np = (mask_tensor.clamp(0.0, 1.0) * 255.0).byte().cpu().numpy()

        mask = Image.fromarray(mask_np, mode="L")
        if mask.size != work.size:
            mask = mask.resize(work.size, Image.Resampling.BILINEAR)
        return _normalize_rgba(_apply_alpha_mask(work, mask), image.size)


class RmbgBiRefNetBackend:
    """Lazy RMBG/BiRefNet CUDA backend built on ``rembg`` + ``onnxruntime-gpu``."""

    def __init__(
        self,
        model_name: str = DEFAULT_RMBG_MODEL_NAME,
        *,
        require_cuda: bool = True,
    ) -> None:
        if not model_name.strip():
            raise ValueError("model_name must be non-empty")
        self._model_name = model_name.strip()
        self._require_cuda = require_cuda
        self._rembg: Any | None = None
        self._session: Any | None = None

    @property
    def model_name(self) -> str:
        """RMBG model identifier such as ``birefnet-general``."""

        return self._model_name

    def load(self) -> None:
        with PROCESS_GPU_LOCK:
            self._load_locked()

    def _load_locked(self) -> None:
        if self._session is not None:
            return
        try:
            rembg = importlib.import_module("rembg")
        except ImportError as exc:
            raise GpuError(
                "BiRefNet segmentation requires the optional 'rembg' dependency"
            ) from exc

        if self._require_cuda:
            try:
                onnxruntime = importlib.import_module("onnxruntime")
            except ImportError as exc:
                raise GpuError(
                    "CUDA BiRefNet segmentation requires 'onnxruntime-gpu'"
                ) from exc
            providers = tuple(str(provider) for provider in onnxruntime.get_available_providers())
            if "CUDAExecutionProvider" not in providers:
                raise GpuError(
                    "onnxruntime CUDAExecutionProvider is unavailable; "
                    f"installed providers={list(providers)}"
                )

        try:
            session = rembg.new_session(
                model_name=self._model_name,
                providers=("CUDAExecutionProvider", "CPUExecutionProvider"),
            )
        except Exception as exc:
            raise GpuError(
                f"Failed to initialize RMBG BiRefNet session '{self._model_name}': {exc}"
            ) from exc

        if self._require_cuda:
            inner = getattr(session, "inner_session", None)
            active_providers = (
                tuple(str(p) for p in inner.get_providers())
                if inner is not None and callable(getattr(inner, "get_providers", None))
                else ()
            )
            if active_providers and "CUDAExecutionProvider" not in active_providers:
                raise GpuError(
                    "rembg BiRefNet silently fell back to CPU "
                    f"(active_providers={list(active_providers)})"
                )

        self._rembg = rembg
        self._session = session

    def unload(self) -> None:
        with PROCESS_GPU_LOCK:
            self._session = None
            self._rembg = None
            gc.collect()

    def segment_rgba(self, image: Image.Image) -> Image.Image:
        with PROCESS_GPU_LOCK:
            if self._session is None or self._rembg is None:
                self._load_locked()
            assert self._session is not None
            assert self._rembg is not None
            work = _downscale_for_segmentation(image)
            raw_mask = self._rembg.remove(
                work,
                session=self._session,
                only_mask=True,
                post_process_mask=True,
            )
        if not isinstance(raw_mask, Image.Image):
            raise GpuError(
                f"rembg returned an unexpected mask type: {type(raw_mask).__name__}"
            )
        return _normalize_rgba(_apply_alpha_mask(image, raw_mask), image.size)


class OnnxU2NetCpuBackend:
    """Deterministic local ``u2net.onnx`` CPU fallback with SHA-256 verification."""

    def __init__(
        self,
        model_path: str | Path | None = None,
        *,
        expected_sha256: str | None = None,
    ) -> None:
        self._model_path = Path(model_path) if model_path is not None else None
        normalized_sha = expected_sha256.strip().lower() if expected_sha256 else ""
        if normalized_sha and not _SHA256_PATTERN.fullmatch(normalized_sha):
            raise ValueError(
                "expected_sha256 must be a 64-character hexadecimal digest, "
                f"got {expected_sha256!r}"
            )
        self._expected_sha256 = normalized_sha or None
        self._session: Any | None = None
        self._input_name: str | None = None
        self._np: Any | None = None

    @property
    def model_path(self) -> Path:
        """Configured local ONNX path or the ``U2NET_HOME`` default."""

        return self._model_path if self._model_path is not None else default_u2net_model_path()

    def load(self) -> None:
        if self._session is not None:
            return
        model_path = self.model_path
        if not model_path.is_file():
            raise GpuError(f"Local u2net.onnx fallback model not found: {model_path}")
        if self._expected_sha256 is not None:
            verify_sha256(model_path, self._expected_sha256)

        try:
            onnxruntime = importlib.import_module("onnxruntime")
            numpy = importlib.import_module("numpy")
        except ImportError as exc:
            raise GpuError(
                "Local u2net.onnx fallback requires optional 'onnxruntime' and 'numpy'"
            ) from exc

        try:
            session = onnxruntime.InferenceSession(
                str(model_path),
                providers=["CPUExecutionProvider"],
            )
        except Exception as exc:
            raise GpuError(f"Failed to initialize u2net.onnx CPU session: {exc}") from exc
        inputs = session.get_inputs()
        if not inputs:
            raise GpuError("u2net.onnx session has no inputs")

        self._np = numpy
        self._input_name = str(inputs[0].name)
        self._session = session

    def unload(self) -> None:
        self._session = None
        self._input_name = None
        self._np = None
        gc.collect()

    def segment_rgba(self, image: Image.Image) -> Image.Image:
        if self._session is None or self._input_name is None or self._np is None:
            self.load()
        assert self._session is not None
        assert self._input_name is not None
        assert self._np is not None
        np = self._np

        rgb = image.convert("RGB")
        resized = rgb.resize((_U2NET_INPUT_SIZE, _U2NET_INPUT_SIZE), Image.Resampling.BILINEAR)
        array = np.asarray(resized, dtype=np.float32) / 255.0
        mean = np.asarray(_IMAGENET_MEAN, dtype=np.float32)
        std = np.asarray(_IMAGENET_STD, dtype=np.float32)
        array = (array - mean) / std
        tensor = np.transpose(array, (2, 0, 1))[np.newaxis, ...].astype(np.float32)

        try:
            outputs = self._session.run(None, {self._input_name: tensor})
        except Exception as exc:
            raise GpuError(f"u2net.onnx CPU inference failed: {exc}") from exc
        if not outputs:
            raise GpuError("u2net.onnx returned no output tensors")

        prediction = np.asarray(outputs[0], dtype=np.float32).squeeze()
        if prediction.ndim != 2:
            raise GpuError(f"u2net.onnx returned an unexpected mask shape: {prediction.shape}")
        minimum = float(prediction.min())
        maximum = float(prediction.max())
        if maximum - minimum < 1e-6:
            mask = Image.new("L", resized.size, 255)
        else:
            scaled = (prediction - minimum) / (maximum - minimum)
            mask = Image.fromarray((scaled * 255.0).astype(np.uint8), mode="L")
        mask = mask.resize(rgb.size, Image.Resampling.LANCZOS)
        return _apply_alpha_mask(rgb, mask)


class BiRefNetSegmenter:
    """Tier-B BiRefNet segmenter handle with automatic U2Net CPU fallback."""

    def __init__(
        self,
        backend: SegmentationBackend | None = None,
        *,
        primary_backend: SegmentationBackend | None = None,
        fallback_backend: SegmentationBackend | None = None,
        u2net_model_path: str | Path | None = None,
        u2net_sha256: str | None = None,
        model_id: str = DEFAULT_BIREFNET_MODEL_ID,
        estimated_vram_mb: int = BIREFNET_ESTIMATED_VRAM_MB,
        enable_cpu_fallback: bool = True,
    ) -> None:
        if not model_id.strip():
            raise ValueError("model_id must be non-empty")
        if estimated_vram_mb < 0:
            raise ValueError(
                f"estimated_vram_mb must be >= 0, got {estimated_vram_mb}"
            )
        if backend is not None and primary_backend is not None:
            raise ValueError("Pass either 'backend' or 'primary_backend', not both")

        expected_sha = (
            u2net_sha256
            if u2net_sha256 is not None
            else os.environ.get(U2NET_SHA256_ENV, "")
        )
        self._model_id = model_id.strip()
        self._estimated_vram_mb = int(estimated_vram_mb)
        primary = backend if backend is not None else primary_backend
        self._secondary_cuda: SegmentationBackend | None = None
        if primary is not None:
            self._primary: SegmentationBackend = primary
        else:
            self._primary = TorchBiRefNetCudaBackend()
            self._secondary_cuda = RmbgBiRefNetBackend()
        if fallback_backend is not None:
            self._fallback: SegmentationBackend | None = fallback_backend
        elif enable_cpu_fallback:
            self._fallback = OnnxU2NetCpuBackend(
                u2net_model_path,
                expected_sha256=expected_sha,
            )
        else:
            self._fallback = None
        self._active: SegmentationBackend | None = None
        self._loaded = False
        self._using_cpu_fallback = False
        self._external_cpu_mode = False

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def tier(self) -> GPUTier:
        return GPUTier.TIER_B_STUDIO

    @property
    def estimated_vram_mb(self) -> int:
        return self._estimated_vram_mb

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def using_cpu_fallback(self) -> bool:
        """``True`` when the local ``u2net.onnx`` CPU path is active."""

        return self._using_cpu_fallback

    @property
    def active_backend(self) -> SegmentationBackend | None:
        """Currently selected primary or fallback backend."""

        return self._active

    def load(self) -> None:
        """Load the CUDA backend, falling back to local U2Net when unsupported/failing."""

        external_busy = False
        if isinstance(self._primary, (RmbgBiRefNetBackend, TorchBiRefNetCudaBackend)):
            metrics = read_system_gpu_metrics()
            external_busy = is_external_gpu_busy(
                metrics,
                os_allocated_mb=current_process_gpu_allocated_mb(),
            )
        if external_busy:
            self.load_cpu_fallback()
            return
        if self._external_cpu_mode:
            self.unload()
        if self._loaded:
            return
        try:
            _load_backend(self._primary)
        except Exception as exc:
            _unload_backend(self._primary)
            if self._secondary_cuda is not None:
                try:
                    _load_backend(self._secondary_cuda)
                except Exception as sec_exc:
                    _unload_backend(self._secondary_cuda)
                    logger.warning(
                        "BiRefNet CUDA backends unavailable (%s; %s); "
                        "falling back to u2net.onnx CPU",
                        exc,
                        sec_exc,
                    )
                else:
                    self._active = self._secondary_cuda
                    self._using_cpu_fallback = False
                    self._external_cpu_mode = False
                    self._loaded = True
                    return
            else:
                logger.warning(
                    "BiRefNet CUDA backend unavailable (%s); falling back to u2net.onnx CPU",
                    exc,
                )
            fallback = self._fallback
            if fallback is None:
                raise GpuError(
                    f"BiRefNet backend failed and CPU fallback is disabled: {exc}"
                ) from exc
            try:
                _load_backend(fallback)
            except Exception as fallback_exc:
                raise GpuError(
                    f"BiRefNet backend failed ({exc}) and u2net CPU fallback failed "
                    f"({fallback_exc})"
                ) from fallback_exc
            self._active = fallback
            self._using_cpu_fallback = True
            self._external_cpu_mode = False
        else:
            self._active = self._primary
            self._using_cpu_fallback = False
            self._external_cpu_mode = False
        self._loaded = True

    def load_cpu_fallback(self) -> None:
        """Immediately release BiRefNet CUDA state and activate its CPU-safe backend."""
        fallback = self._fallback
        if fallback is None:
            raise GpuError("BiRefNet CPU fallback is disabled while external GPU load is active")
        if self._loaded and self._active is fallback:
            self._using_cpu_fallback = True
            self._external_cpu_mode = True
            return
        _unload_backend(self._primary)
        if self._active is not None and self._active is not self._primary:
            _unload_backend(self._active)
        try:
            _load_backend(fallback)
        except Exception as exc:
            self._active = None
            self._loaded = False
            self._using_cpu_fallback = False
            self._external_cpu_mode = False
            raise GpuError(f"Unable to activate BiRefNet CPU-safe fallback: {exc}") from exc
        self._active = fallback
        self._loaded = True
        self._using_cpu_fallback = True
        self._external_cpu_mode = True

    def _switch_to_fallback(self, cause: BaseException) -> None:
        fallback = self._fallback
        if fallback is None or self._active is fallback:
            raise GpuError(
                f"BiRefNet segmentation failed with no CPU fallback available: {cause}"
            ) from cause
        if self._active is not None:
            _unload_backend(self._active)
        try:
            _load_backend(fallback)
        except Exception as exc:
            self._active = None
            self._loaded = False
            self._using_cpu_fallback = False
            raise GpuError(f"u2net CPU fallback failed to load: {exc}") from exc
        logger.warning("Switched BiRefNet segmentation to u2net.onnx CPU fallback: %s", cause)
        self._active = fallback
        self._using_cpu_fallback = True
        self._external_cpu_mode = False

    def segment_rgba(self, image: Image.Image) -> Image.Image:
        """Segment ``image`` and return an RGBA cutout at the original resolution."""

        image = ImageOps.exif_transpose(image).convert("RGB")
        # Recheck before every image so an already-resident CUDA session yields
        # immediately when a game begins and can resume after it exits.
        self.load()
        active = self._active
        if active is None:
            raise GpuError("BiRefNetSegmenter is not loaded")

        try:
            output = active.segment_rgba(image)
        except Exception as exc:
            self._switch_to_fallback(exc)
            fallback = self._active
            assert fallback is not None
            try:
                output = fallback.segment_rgba(image)
            except Exception as fallback_exc:
                raise GpuError(
                    f"u2net CPU fallback segmentation failed: {fallback_exc}"
                ) from fallback_exc
        return _normalize_rgba(output, image.size)

    def unload(self) -> None:
        """Release both primary and fallback backends."""

        _unload_backend(self._primary)
        if self._secondary_cuda is not None:
            _unload_backend(self._secondary_cuda)
        if self._fallback is not None:
            _unload_backend(self._fallback)
        self._active = None
        self._loaded = False
        self._using_cpu_fallback = False
        self._external_cpu_mode = False
        gc.collect()


__all__ = [
    "BIREFNET_ESTIMATED_VRAM_MB",
    "DEFAULT_BIREFNET_MODEL_ID",
    "DEFAULT_RMBG_MODEL_NAME",
    "DEFAULT_U2NET_FILENAME",
    "U2NET_SHA256_ENV",
    "BiRefNetSegmenter",
    "LoadableSegmentationBackend",
    "ModelIntegrityError",
    "OnnxU2NetCpuBackend",
    "DEFAULT_SEGMENTATION_MAX_EDGE_PX",
    "DEFAULT_TORCH_BIREFNET_HF_MODEL",
    "RmbgBiRefNetBackend",
    "TorchBiRefNetCudaBackend",
    "SegmentationBackend",
    "compute_sha256",
    "default_u2net_model_path",
    "resolve_u2net_model_path",
    "verify_sha256",
]
