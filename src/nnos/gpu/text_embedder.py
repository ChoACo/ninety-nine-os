"""Offline-first dense text embeddings, with stable hashing fallback."""

from __future__ import annotations

import hashlib
import importlib
import logging
import re
from typing import Any, cast

import numpy as np

from nnos.gpu.model_loading import prepare_model_loading
from nnos.gpu.telemetry import (
    current_process_gpu_allocated_mb,
    is_external_gpu_busy,
    read_system_gpu_metrics,
)

logger = logging.getLogger(__name__)
DEFAULT_TEXT_EMBEDDER_MODEL = "BAAI/bge-m3"
FALLBACK_TEXT_DIMENSION = 384
FALLBACK_TEXT_MODEL_ID = "fallback-hash-text-v1"


class LocalDenseTextEmbedder:
    """Generate normalized vectors without downloading weights at runtime."""

    def __init__(self, model_id: str = DEFAULT_TEXT_EMBEDDER_MODEL) -> None:
        self._configured_model_id = model_id
        self.model_id = model_id
        self._torch: Any = None
        self._tokenizer: Any = None
        self._model: Any = None

    def embed(self, texts: list[str] | tuple[str, ...]) -> np.ndarray:
        if not texts:
            return np.empty((0, FALLBACK_TEXT_DIMENSION), dtype=np.float32)
        metrics = read_system_gpu_metrics()
        if is_external_gpu_busy(metrics, os_allocated_mb=current_process_gpu_allocated_mb()):
            self.model_id = FALLBACK_TEXT_MODEL_ID
            return np.stack([self._fallback(text) for text in texts])
        try:
            if self._load():
                torch, tokenizer, model = self._torch, self._tokenizer, self._model
                if torch is not None and tokenizer is not None and model is not None:
                    encoded = tokenizer(
                        list(texts),
                        padding=True,
                        truncation=True,
                        max_length=512,
                        return_tensors="pt",
                    )
                    device = next(model.parameters()).device
                    outputs: list[np.ndarray] = []
                    for offset in range(0, len(texts), 8):
                        batch = {
                            key: value[offset : offset + 8].to(device)
                            for key, value in encoded.items()
                        }
                        with torch.inference_mode():
                            output = model(**batch).last_hidden_state.float()
                            mask = batch["attention_mask"].unsqueeze(-1).float()
                            pooled = (output * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1)
                            pooled = torch.nn.functional.normalize(pooled, p=2, dim=1)
                        outputs.append(
                            cast(
                                np.ndarray,
                                pooled.cpu().numpy().astype(np.float32, copy=False),
                            )
                        )
                    return np.concatenate(outputs, axis=0)
        except Exception as exc:
            logger.info("Local text embedder unavailable; using deterministic fallback: %s", exc)
        finally:
            self.unload()
        self.model_id = FALLBACK_TEXT_MODEL_ID
        return np.stack([self._fallback(text) for text in texts])

    def _load(self) -> bool:
        try:
            load_options = prepare_model_loading()
            if load_options["local_files_only"]:
                self.model_id = FALLBACK_TEXT_MODEL_ID
                return False
            import torch

            transformers = importlib.import_module("transformers")

            tokenizer = transformers.AutoTokenizer.from_pretrained(
                self._configured_model_id, **load_options
            )
            model = transformers.AutoModel.from_pretrained(
                self._configured_model_id, **load_options
            )
            device = "cuda" if torch.cuda.is_available() else "cpu"
            model = model.to(
                device=device, **({"dtype": torch.float16} if device == "cuda" else {})
            )
            model.eval()
            self._torch, self._tokenizer, self._model = torch, tokenizer, model
            self.model_id = self._configured_model_id
            return True
        except Exception as exc:
            self.model_id = FALLBACK_TEXT_MODEL_ID
            logger.debug("Text embedder weights are not locally available: %s", exc)
            return False

    @staticmethod
    def _fallback(text: str) -> np.ndarray:
        vector = np.zeros(FALLBACK_TEXT_DIMENSION, dtype=np.float32)
        normalized = re.sub(r"\s+", " ", text.casefold()).strip()
        aliases = (
            (r"mexico\s*66", " mexico66 " + "series_model " * 8),
            (r"멕시코\s*66", " mexico66 " + "series_model " * 8),
            (r"series|시리즈", " series_model " * 8),
            (r"nippon\s*made|니폰\s*메이드|日本製", " japan_made " * 8),
            (r"onitsuka\s*tiger|오니츠카\s*타이거|오니츠카타이거", " onitsuka_brand " * 8),
        )
        for pattern, replacement in aliases:
            normalized = re.sub(pattern, replacement, normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"\s+", " ", normalized).strip()
        tokens = re.findall(r"[0-9a-z]+|[가-힣]+", normalized)
        features = list(tokens) + [
            normalized[i : i + 2] for i in range(max(0, len(normalized) - 1))
        ]
        for feature in features:
            digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "little") % FALLBACK_TEXT_DIMENSION
            vector[index] += 1.0 if digest[4] & 1 else -1.0
        norm = float(np.linalg.norm(vector))
        return vector / norm if norm else vector

    def unload(self) -> None:
        torch = self._torch
        self._model = self._tokenizer = self._torch = None
        if torch is not None:
            try:
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception as exc:
                logger.debug("Text embedder CUDA cache release failed: %s", exc)


__all__ = [
    "DEFAULT_TEXT_EMBEDDER_MODEL",
    "FALLBACK_TEXT_DIMENSION",
    "FALLBACK_TEXT_MODEL_ID",
    "LocalDenseTextEmbedder",
]
