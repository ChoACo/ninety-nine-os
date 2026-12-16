"""Locally computed visual embeddings with a deterministic Pillow fallback."""

from __future__ import annotations

import importlib
import importlib.util
import logging
import os
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

import numpy as np
from PIL import Image, ImageOps

from nnos.gpu.cuda_guard import PROCESS_GPU_LOCK
from nnos.gpu.model_loading import prepare_model_loading
from nnos.gpu.telemetry import (
    current_process_gpu_allocated_mb,
    is_external_gpu_busy,
    read_system_gpu_metrics,
)

logger = logging.getLogger(__name__)

DEFAULT_VISUAL_MODEL = "google/siglip-so400m-patch14-384"
FALLBACK_VISUAL_MODEL = "fallback-color-spatial-v1"

_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV = frozenset({"0", "false", "no", "off"})
_TORCH_MISSING_LOGGED = False


def _read_bool_env(name: str) -> bool | None:
    raw = os.getenv(name, "").strip().lower()
    if raw in _TRUTHY_ENV:
        return True
    if raw in _FALSY_ENV:
        return False
    return None


def is_local_siglip_disabled() -> bool:
    """Return True when local GPU/CPU visual embedding must stay disabled (e.g. Server PC)."""
    explicit = _read_bool_env("NNOS_DISABLE_LOCAL_SIGLIP")
    if explicit is not None:
        return explicit
    return _read_bool_env("NNOS_SERVER_HEADLESS_HUB") is True


def is_server_learning_disabled() -> bool:
    """Return True when background market-learning loops are disabled (e.g. Server PC)."""
    explicit = _read_bool_env("NNOS_DISABLE_LEARNING_LOOP")
    if explicit is not None:
        return explicit
    return _read_bool_env("NNOS_SERVER_HEADLESS_HUB") is True or is_local_siglip_disabled()


@runtime_checkable
class VisualEmbedder(Protocol):
    """Injectable contract for local image embedding implementations."""

    @property
    def model_id(self) -> str:
        """Stable identifier used to isolate vectors in the local cache."""
        return "injected-visual-embedder-v1"

    def embed_images(self, images: Sequence[Image.Image]) -> np.ndarray:
        """Return L2-normalized float32 image vectors with shape ``(N, D)``."""
        return np.empty((len(images), 0), dtype=np.float32)

    def unload(self) -> None:
        """Release any model and accelerator memory held by this embedder."""
        return None


class FallbackVisualEmbedder:
    """Deterministic spatial RGB histograms computed with Pillow and NumPy."""

    model_id = FALLBACK_VISUAL_MODEL
    _GRID_SIZE = 4
    _BINS = 8

    def embed_images(self, images: Sequence[Image.Image]) -> np.ndarray:
        """Describe global colors and their coarse spatial arrangement."""
        vectors = [self._embed_one(image) for image in images]
        if not vectors:
            return np.empty((0, self._dimension()), dtype=np.float32)
        return np.stack(vectors).astype(np.float32, copy=False)

    @classmethod
    def _dimension(cls) -> int:
        return cls._GRID_SIZE * cls._GRID_SIZE * 3 * cls._BINS + 3 * cls._BINS

    @classmethod
    def _embed_one(cls, source: Image.Image) -> np.ndarray:
        image = ImageOps.exif_transpose(source)
        image.thumbnail((256, 256), Image.Resampling.BILINEAR)
        image = image.convert("RGB")
        pixels = np.asarray(image, dtype=np.uint8)
        features: list[float] = []
        height, width, _channels = pixels.shape
        for grid_y in range(cls._GRID_SIZE):
            top = grid_y * height // cls._GRID_SIZE
            bottom = max(top + 1, (grid_y + 1) * height // cls._GRID_SIZE)
            for grid_x in range(cls._GRID_SIZE):
                left = grid_x * width // cls._GRID_SIZE
                right = max(left + 1, (grid_x + 1) * width // cls._GRID_SIZE)
                region = pixels[top:bottom, left:right]
                for channel in range(3):
                    histogram, _edges = np.histogram(
                        region[:, :, channel], bins=cls._BINS, range=(0, 256)
                    )
                    total = max(1.0, float(histogram.sum()))
                    features.extend((histogram / total).tolist())
        for channel in range(3):
            histogram, _edges = np.histogram(pixels[:, :, channel], bins=cls._BINS, range=(0, 256))
            total = max(1.0, float(histogram.sum()))
            features.extend((histogram / total).tolist())
        vector = np.asarray(features, dtype=np.float32)
        norm = float(np.linalg.norm(vector))
        if norm > 0:
            vector /= norm
        return vector

    def unload(self) -> None:
        """No persistent resources are held by the CPU fallback."""
        return None


class LocalSiglipVisualEmbedder:
    """Lazily load a local SigLIP image encoder, falling back without raising."""

    def __init__(self, model_id: str | None = None, *, batch_size: int = 8) -> None:
        configured = (
            model_id
            or os.environ.get("NNOS_VISUAL_MODEL")
            or os.environ.get("NNOS_VISUAL_EMBED_MODEL", DEFAULT_VISUAL_MODEL)
        )
        if configured not in {
            "google/siglip-base-patch16-384",
            "google/siglip-so400m-patch14-384",
        }:
            logger.warning(
                "Unsupported visual model %r; using the default SigLIP model", configured
            )
            configured = DEFAULT_VISUAL_MODEL
        self._configured_model_id = configured
        self._active_model_id = configured
        self._batch_size = max(1, int(batch_size))
        self._fallback = FallbackVisualEmbedder()
        self._model: Any = None
        self._processor: Any = None
        self._torch: Any = None
        self._device = "cpu"
        self._load_attempted = False
        self._yielding_to_external_gpu = False
        self._lock = PROCESS_GPU_LOCK

    @property
    def model_id(self) -> str:
        """Return the active model ID, distinguishing fallback-cache vectors."""
        return self._active_model_id

    def _load_model(self) -> bool:
        global _TORCH_MISSING_LOGGED
        if self._load_attempted:
            return self._model is not None and self._processor is not None
        self._load_attempted = True
        if is_local_siglip_disabled():
            self._active_model_id = FALLBACK_VISUAL_MODEL
            return False
        if importlib.util.find_spec("torch") is None:
            if not _TORCH_MISSING_LOGGED:
                _TORCH_MISSING_LOGGED = True
                logger.info(
                    "Local SigLIP unavailable; using deterministic visual fallback: "
                    "No module named 'torch'"
                )
            self._active_model_id = FALLBACK_VISUAL_MODEL
            return False
        try:
            load_options = prepare_model_loading()
            if load_options["local_files_only"]:
                self._active_model_id = FALLBACK_VISUAL_MODEL
                return False
            import torch

            transformers = importlib.import_module("transformers")

            device = "cuda" if torch.cuda.is_available() else "cpu"
            processor = transformers.AutoProcessor.from_pretrained(
                self._configured_model_id, **load_options
            )
            model = transformers.AutoModel.from_pretrained(
                self._configured_model_id, **load_options
            )
            if device == "cuda":
                model = model.to(device=device, dtype=torch.float16)
            else:
                model = model.to(device=device)
            model.eval()
            self._torch = torch
            self._processor = processor
            self._model = model
            self._device = device
            return True
        except Exception as exc:
            logger.info("Local SigLIP unavailable; using deterministic visual fallback: %s", exc)
            self._model = None
            self._processor = None
            self._torch = None
            self._active_model_id = FALLBACK_VISUAL_MODEL
            return False

    def embed_images(self, images: Sequence[Image.Image]) -> np.ndarray:
        """Embed a batch on CUDA fp16 when available, with a CPU-safe fallback."""
        if not images:
            return np.empty((0, 0), dtype=np.float32)
        with self._lock:
            metrics = read_system_gpu_metrics()
            external_busy = is_external_gpu_busy(
                metrics,
                os_allocated_mb=current_process_gpu_allocated_mb(),
            )
            if external_busy:
                if self._model is not None:
                    self.unload()
                self._yielding_to_external_gpu = True
                self._load_attempted = False
                self._active_model_id = FALLBACK_VISUAL_MODEL
                return self._fallback.embed_images(images)
            if self._yielding_to_external_gpu:
                # A new task after the external load clears may initialize CUDA again.
                self._yielding_to_external_gpu = False
                self._load_attempted = False
                self._active_model_id = self._configured_model_id
            if not self._load_model():
                return self._fallback.embed_images(images)
            try:
                torch: Any = self._torch
                processor: Any = self._processor
                model: Any = self._model
                if torch is None or processor is None or model is None:
                    return self._fallback.embed_images(images)
                normalized = [ImageOps.exif_transpose(image).convert("RGB") for image in images]
                # Two deterministic views improve sensitivity to small marks while
                # keeping the same model-scoped cache identity and output dimension.
                multi_scale = [
                    view for image in normalized for view in (image, _center_crop_70(image))
                ]
                batches: list[np.ndarray] = []
                for offset in range(0, len(multi_scale), self._batch_size):
                    batch = multi_scale[offset : offset + self._batch_size]
                    encoded = processor(images=batch, return_tensors="pt")
                    inputs: dict[str, object] = {}
                    for key, value in encoded.items():
                        if not hasattr(value, "to"):
                            continue
                        tensor = value.to(self._device)
                        if self._device == "cuda" and key == "pixel_values":
                            tensor = tensor.to(dtype=torch.float16)
                        inputs[key] = tensor
                    with torch.inference_mode():
                        result = model.get_image_features(**inputs)
                    if hasattr(result, "pooler_output"):
                        result = result.pooler_output
                    if isinstance(result, tuple):
                        result = result[0]
                    vectors = torch.nn.functional.normalize(result.float(), p=2, dim=1)
                    batches.append(vectors.detach().cpu().numpy().astype(np.float32, copy=False))
                vectors = np.concatenate(batches, axis=0)
                combined = 0.65 * vectors[0::2] + 0.35 * vectors[1::2]
                norms = np.linalg.norm(combined, axis=1, keepdims=True)
                return (combined / np.maximum(norms, 1e-12)).astype(np.float32)
            except Exception as exc:
                logger.warning(
                    "SigLIP inference failed; using deterministic visual fallback: %s", exc
                )
                self.unload()
                self._load_attempted = True
                self._active_model_id = FALLBACK_VISUAL_MODEL
                return self._fallback.embed_images(images)

    def unload(self) -> None:
        """Drop model references and return cached CUDA allocations to the driver."""
        with self._lock:
            torch = self._torch
            had_model = self._model is not None
            self._model = None
            self._processor = None
            self._torch = None
            self._device = "cpu"
            if had_model:
                self._load_attempted = False
                self._active_model_id = self._configured_model_id
            if torch is not None:
                try:
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception as exc:
                    logger.debug("Unable to release CUDA cache cleanly: %s", exc)


__all__ = [
    "DEFAULT_VISUAL_MODEL",
    "FALLBACK_VISUAL_MODEL",
    "FallbackVisualEmbedder",
    "LocalSiglipVisualEmbedder",
    "VisualEmbedder",
    "is_local_siglip_disabled",
    "is_server_learning_disabled",
]


def _center_crop_70(image: Image.Image) -> Image.Image:
    width, height = image.size
    crop_width = max(1, round(width * 0.70))
    crop_height = max(1, round(height * 0.70))
    left = (width - crop_width) // 2
    top = (height - crop_height) // 2
    return image.crop((left, top, left + crop_width, top + crop_height))
