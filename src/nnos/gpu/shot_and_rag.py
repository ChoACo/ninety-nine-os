"""Tier-A SigLIP shot classification, float16 embedding codec, and Visual RAG.

This module deliberately keeps every heavy dependency (``torch``, ``transformers``,
``PIL``, ``numpy``) behind lazy runtime imports. The float16 wire format uses only
the standard-library :mod:`struct` module (``"<{dim}e"``), so a 1152-dimension
SigLIP embedding is exactly ``1152 * 2 = 2_304`` bytes and can be scored with
pure Python cosine similarity in tests and CPU fallback mode.
"""

from __future__ import annotations

import gc
import importlib
import logging
import math
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import ChannelCode, GenderTarget, ShotType
from nnos.gpu.vram_orchestrator import GpuError, GPUTier
from nnos.ledger.connection import LedgerDatabase

logger = logging.getLogger(__name__)

DEFAULT_SIGLIP_MODEL_ID: str = "siglip_so400m"
DEFAULT_SIGLIP_HF_MODEL: str = "google/siglip-so400m-patch14-384"
DEFAULT_EMBEDDING_DIM: int = 1_152
DEFAULT_VISUAL_RAG_MIN_SIMILARITY: float = 0.80
SIGLIP_ESTIMATED_VRAM_MB: int = 1_500

_SIMILARITY_TOLERANCE: float = 0.001  # absorbs IEEE-754 float16 quantization noise
_F16_STRUCT_PREFIX: str = "<"


# ---------------------------------------------------------------------------
# Visual RAG match contract
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VisualRAGMatch:
    """Historical SKU match retrieved via local SigLIP embedding cosine similarity."""

    sku_id: str
    similarity: float
    brand: str = ""
    category: str = ""
    size: str = ""
    gender_target: GenderTarget | None = None
    final_sold_price_krw: int | None = None
    base_list_price_krw: int | None = None
    sold_channel: ChannelCode | None = None

    def __post_init__(self) -> None:
        if not self.sku_id.strip():
            raise ValueError("VisualRAGMatch.sku_id must be non-empty")
        if not (-1.000_1 <= self.similarity <= 1.000_1):
            raise ValueError(
                f"VisualRAGMatch.similarity must be within [-1.0, 1.0], got {self.similarity}"
            )
        if self.final_sold_price_krw is not None and (
            isinstance(self.final_sold_price_krw, bool) or self.final_sold_price_krw < 0
        ):
            raise ValueError(
                f"final_sold_price_krw must be a non-negative integer KRW, "
                f"got {self.final_sold_price_krw!r}"
            )
        if self.base_list_price_krw is not None and (
            isinstance(self.base_list_price_krw, bool) or self.base_list_price_krw < 0
        ):
            raise ValueError(
                f"base_list_price_krw must be a non-negative integer KRW, "
                f"got {self.base_list_price_krw!r}"
            )

    @property
    def final_sold_price(self) -> int | None:
        """Database-column spelling alias for ``final_sold_price_krw``."""

        return self.final_sold_price_krw


# ---------------------------------------------------------------------------
# Pure standard-library IEEE-754 float16 codec and cosine similarity
# ---------------------------------------------------------------------------


def _as_finite_floats(vec: Sequence[float], *, field: str) -> tuple[float, ...]:
    values = tuple(float(value) for value in vec)
    for value in values:
        if not math.isfinite(value):
            raise ValueError(f"{field} must contain only finite floats, got {value!r}")
    return values


def encode_f16_vector(vec: Sequence[float]) -> bytes:
    """Serialize a vector as little-endian IEEE-754 float16 (``<{dim}e``)."""

    values = _as_finite_floats(vec, field="vec")
    if not values:
        raise ValueError("vec must contain at least one element")
    try:
        return struct.pack(f"{_F16_STRUCT_PREFIX}{len(values)}e", *values)
    except (OverflowError, struct.error) as exc:
        raise ValueError("vec contains a value outside the IEEE-754 float16 range") from exc


def decode_f16_vector(blob: bytes) -> tuple[float, ...]:
    """Deserialize a little-endian IEEE-754 float16 byte string."""

    raw = bytes(blob)
    if not raw:
        return ()
    if len(raw) % 2 != 0:
        raise ValueError(f"float16 blob length must be even, got {len(raw)} bytes")
    dimension = len(raw) // 2
    return struct.unpack(f"{_F16_STRUCT_PREFIX}{dimension}e", raw)


def l2_normalize(vec: Sequence[float]) -> tuple[float, ...]:
    """Return the L2-normalized vector; a zero vector stays all zeros."""

    values = _as_finite_floats(vec, field="vec")
    if not values:
        raise ValueError("vec must contain at least one element")
    norm = math.hypot(*values)
    if norm == 0.0:
        return tuple(0.0 for _ in values)
    if not math.isfinite(norm):
        raise ValueError("vec L2 norm overflowed the finite float range")
    return tuple(value / norm for value in values)


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    """Compute cosine similarity in pure Python without importing ``numpy``."""

    left_values = _as_finite_floats(left, field="left")
    right_values = _as_finite_floats(right, field="right")
    if not left_values or not right_values:
        raise ValueError("cosine_similarity requires non-empty vectors")
    if len(left_values) != len(right_values):
        raise ValueError(
            f"vector dimension mismatch: {len(left_values)} != {len(right_values)}"
        )

    dot = math.fsum(a * b for a, b in zip(left_values, right_values, strict=True))
    left_norm = math.hypot(*left_values)
    right_norm = math.hypot(*right_values)
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0

    similarity = dot / (left_norm * right_norm)
    return max(-1.0, min(1.0, similarity))


# ---------------------------------------------------------------------------
# Embedding repository over ``sku_embeddings``
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SkuEmbedding:
    """Stored SigLIP embeddings and micro thumbnail for one SKU."""

    sku_id: str
    model_id: str
    vector_dim: int
    front_embedding_f16: bytes
    tag_embedding_f16: bytes | None = None
    micro_thumb_webp: bytes | None = None
    created_at: str = ""

    def __post_init__(self) -> None:
        if not self.sku_id.strip():
            raise ValueError("SkuEmbedding.sku_id must be non-empty")
        if not self.model_id.strip():
            raise ValueError("SkuEmbedding.model_id must be non-empty")
        if self.vector_dim <= 0:
            raise ValueError(f"SkuEmbedding.vector_dim must be > 0, got {self.vector_dim}")
        if len(self.front_embedding_f16) != self.vector_dim * 2:
            raise ValueError(
                "front_embedding_f16 must be exactly vector_dim * 2 bytes, "
                f"got {len(self.front_embedding_f16)} for dim {self.vector_dim}"
            )
        if self.tag_embedding_f16 is not None and len(self.tag_embedding_f16) != (
            self.vector_dim * 2
        ):
            raise ValueError("tag_embedding_f16 must match front_embedding_f16 dimensions")


def _row_to_embedding(row: Any) -> SkuEmbedding:
    tag_blob = row["tag_embedding_f16"]
    thumb_blob = row["micro_thumb_webp"]
    return SkuEmbedding(
        sku_id=str(row["sku_id"]),
        model_id=str(row["model_id"]),
        vector_dim=int(row["vector_dim"]),
        front_embedding_f16=bytes(row["front_embedding_f16"]),
        tag_embedding_f16=bytes(tag_blob) if tag_blob is not None else None,
        micro_thumb_webp=bytes(thumb_blob) if thumb_blob is not None else None,
        created_at=str(row["created_at"]),
    )


def _coerce_query_vector(
    embedding: bytes | bytearray | memoryview | Sequence[float],
) -> tuple[float, ...]:
    if isinstance(embedding, bytes | bytearray | memoryview):
        return decode_f16_vector(bytes(embedding))
    return _as_finite_floats(embedding, field="query_embedding")


class EmbeddingRepository:
    """Read/write ``sku_embeddings`` and rank historical ``SOLD`` SKUs."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    def save_embedding(
        self,
        sku_id: str,
        *,
        model_id: str,
        front_embedding_f16: bytes,
        tag_embedding_f16: bytes | None = None,
        micro_thumb_webp: bytes | None = None,
        vector_dim: int | None = None,
        created_at: str | None = None,
    ) -> SkuEmbedding:
        """Insert or update the SigLIP embedding row for ``sku_id``."""

        if not sku_id.strip():
            raise ValueError("sku_id must be non-empty")
        if not model_id.strip():
            raise ValueError("model_id must be non-empty")

        front_blob = bytes(front_embedding_f16)
        if not front_blob:
            raise ValueError("front_embedding_f16 must be a non-empty float16 blob")
        if len(front_blob) % 2 != 0:
            raise ValueError(
                f"front_embedding_f16 length must be even, got {len(front_blob)} bytes"
            )
        inferred_dim = len(front_blob) // 2
        dim = inferred_dim if vector_dim is None else int(vector_dim)
        if dim <= 0:
            raise ValueError(f"vector_dim must be > 0, got {dim}")
        if len(front_blob) != dim * 2:
            raise ValueError(
                f"front_embedding_f16 must be {dim * 2} bytes for dim {dim}, "
                f"got {len(front_blob)}"
            )
        tag_blob = bytes(tag_embedding_f16) if tag_embedding_f16 is not None else None
        if tag_blob is not None and len(tag_blob) != dim * 2:
            raise ValueError(
                f"tag_embedding_f16 must be {dim * 2} bytes for dim {dim}, "
                f"got {len(tag_blob)}"
            )
        thumb_blob = bytes(micro_thumb_webp) if micro_thumb_webp is not None else None
        created = created_at or kst_now_iso()

        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO sku_embeddings (
                    sku_id, model_id, vector_dim, front_embedding_f16,
                    tag_embedding_f16, micro_thumb_webp, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku_id) DO UPDATE SET
                    model_id = excluded.model_id,
                    vector_dim = excluded.vector_dim,
                    front_embedding_f16 = excluded.front_embedding_f16,
                    tag_embedding_f16 = excluded.tag_embedding_f16,
                    micro_thumb_webp = excluded.micro_thumb_webp;
                """,
                (sku_id, model_id, dim, front_blob, tag_blob, thumb_blob, created),
            )
            row = conn.execute(
                "SELECT * FROM sku_embeddings WHERE sku_id = ?;", (sku_id,)
            ).fetchone()
        if row is None:
            raise RuntimeError(f"sku_embeddings row vanished after upsert: {sku_id}")
        return _row_to_embedding(row)

    def upsert_embedding(
        self,
        sku_id: str,
        *,
        model_id: str,
        front_embedding_f16: bytes,
        tag_embedding_f16: bytes | None = None,
        micro_thumb_webp: bytes | None = None,
        vector_dim: int | None = None,
        created_at: str | None = None,
    ) -> SkuEmbedding:
        """Explicit alias for :meth:`save_embedding`."""

        return self.save_embedding(
            sku_id,
            model_id=model_id,
            front_embedding_f16=front_embedding_f16,
            tag_embedding_f16=tag_embedding_f16,
            micro_thumb_webp=micro_thumb_webp,
            vector_dim=vector_dim,
            created_at=created_at,
        )

    def get_embedding(self, sku_id: str) -> SkuEmbedding | None:
        """Return one stored embedding row or ``None`` when absent."""

        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM sku_embeddings WHERE sku_id = ?;", (sku_id,)
            ).fetchone()
        return _row_to_embedding(row) if row is not None else None

    def delete_embedding(self, sku_id: str) -> bool:
        """Delete the embedding row for ``sku_id`` and report whether it existed."""

        with self.db.write_transaction() as conn:
            cursor = conn.execute("DELETE FROM sku_embeddings WHERE sku_id = ?;", (sku_id,))
            return cursor.rowcount == 1

    def search_similar_sold(
        self,
        query_embedding: bytes | bytearray | memoryview | Sequence[float],
        top_k: int = 3,
        min_similarity: float = DEFAULT_VISUAL_RAG_MIN_SIMILARITY,
    ) -> list[VisualRAGMatch]:
        """Rank historical ``SOLD`` SKUs by cosine similarity to ``query_embedding``.

        Rows are joined against ``skus`` and restricted to terminal ``SOLD`` inventory,
        which guarantees that ``final_sold_price`` and ``sold_channel`` are present.
        """

        if top_k < 0:
            raise ValueError(f"top_k must be >= 0, got {top_k}")
        if not (-1.0 <= min_similarity <= 1.0):
            raise ValueError(
                f"min_similarity must be within [-1.0, 1.0], got {min_similarity}"
            )
        query_values = _coerce_query_vector(query_embedding)
        if not query_values or top_k == 0:
            return []

        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT
                    e.sku_id,
                    e.vector_dim,
                    e.front_embedding_f16,
                    s.brand,
                    s.category,
                    s.size,
                    s.gender_target,
                    s.final_sold_price,
                    s.base_list_price_krw,
                    s.sold_channel
                FROM sku_embeddings AS e
                JOIN skus AS s ON s.sku_id = e.sku_id
                WHERE s.state = 'SOLD'
                ORDER BY e.sku_id ASC;
                """
            ).fetchall()

        matches: list[VisualRAGMatch] = []
        for row in rows:
            stored_blob = bytes(row["front_embedding_f16"])
            try:
                stored_values = decode_f16_vector(stored_blob)
            except ValueError:
                logger.warning("Skipping malformed sku_embeddings blob for %s", row["sku_id"])
                continue
            if len(stored_values) != len(query_values):
                logger.warning(
                    "Skipping dimension mismatch for %s: stored=%d query=%d",
                    row["sku_id"],
                    len(stored_values),
                    len(query_values),
                )
                continue

            similarity = round(cosine_similarity(query_values, stored_values), 6)
            if similarity < min_similarity - _SIMILARITY_TOLERANCE:
                continue

            sold_channel_raw = row["sold_channel"]
            sold_channel = (
                ChannelCode(str(sold_channel_raw)) if sold_channel_raw is not None else None
            )
            final_price_raw = row["final_sold_price"]
            base_price_raw = row["base_list_price_krw"]
            matches.append(
                VisualRAGMatch(
                    sku_id=str(row["sku_id"]),
                    similarity=similarity,
                    brand=str(row["brand"]),
                    category=str(row["category"]),
                    size=str(row["size"]),
                    gender_target=GenderTarget(str(row["gender_target"])),
                    final_sold_price_krw=(
                        int(final_price_raw) if final_price_raw is not None else None
                    ),
                    base_list_price_krw=(
                        int(base_price_raw) if base_price_raw is not None else None
                    ),
                    sold_channel=sold_channel,
                )
            )

        matches.sort(key=lambda match: (-match.similarity, match.sku_id))
        return matches[:top_k]


# ---------------------------------------------------------------------------
# SigLIP inference protocol and engine
# ---------------------------------------------------------------------------


@runtime_checkable
class VisionEmbedderBackend(Protocol):
    """Deterministic-permitting SigLIP inference contract, injectable in tests."""

    @property
    def model_id(self) -> str:
        """Stable model identifier used by ``sku_embeddings.model_id``."""
        ...

    def load(self) -> None:
        """Materialize model weights and processor state."""
        ...

    def unload(self) -> None:
        """Release model weights and processor state."""
        ...

    def classify_shot(self, image_path: str | Path) -> tuple[ShotType, float]:
        """Return the normalized shot taxonomy label and confidence in ``[0, 1]``."""
        ...

    def embed_image(self, image_path: str | Path) -> Sequence[float]:
        """Return the raw (pre-normalization) SigLIP image embedding."""
        ...


_SHOT_PROMPTS: tuple[tuple[ShotType, tuple[str, ...]], ...] = (
    (
        ShotType.FRONT,
        (
            "a photograph of the front side of a garment laid flat or on a hanger",
            "a full front view of clothing",
        ),
    ),
    (
        ShotType.BACK,
        (
            "a photograph of the back side of a garment",
            "a full back view of clothing",
        ),
    ),
    (
        ShotType.UPPER,
        (
            "a close-up photograph of the upper body chest and shoulders of a garment",
            "a half-body garment shot",
        ),
    ),
    (
        ShotType.DETAIL,
        (
            "a macro close-up of fabric texture, stitching, buttons, or a zipper",
            "a garment detail shot",
        ),
    ),
    (
        ShotType.DEFECT,
        (
            "a close-up photograph of a stain, tear, hole, or damage on clothing",
            "a defect or flaw on a garment",
        ),
    ),
    (
        ShotType.TAG,
        (
            "a photograph of a clothing brand tag or label",
            "a garment brand label close-up",
        ),
    ),
    (
        ShotType.CARE_LABEL,
        (
            "a photograph of a clothing care label with washing symbols and material text",
            "a garment care label close-up",
        ),
    ),
)


def _shot_prompt_labels() -> tuple[str, ...]:
    labels: list[str] = []
    for shot_type, prompts in _SHOT_PROMPTS:
        labels.extend(f"{shot_type.value}: {prompt}" for prompt in prompts)
    return tuple(labels)


class TransformersSiglipBackend:
    """Lazy ``transformers``/``torch``/``PIL`` SigLIP backend for the RTX 5060 Ti."""

    def __init__(
        self,
        model_name: str = DEFAULT_SIGLIP_HF_MODEL,
        *,
        device: str | None = None,
        local_files_only: bool = False,
    ) -> None:
        self._model_name = model_name
        self._requested_device = device
        self._local_files_only = bool(local_files_only)
        self._torch: Any | None = None
        self._transformers: Any | None = None
        self._processor: Any | None = None
        self._model: Any | None = None
        self._device = "cpu"

    @property
    def model_id(self) -> str:
        return DEFAULT_SIGLIP_MODEL_ID

    def load(self) -> None:
        if self._model is not None:
            return
        try:
            self._torch = importlib.import_module("torch")
            self._transformers = importlib.import_module("transformers")
        except ImportError as exc:
            raise GpuError(
                "SigLIP requires optional dependencies 'torch' and 'transformers'"
            ) from exc

        torch_mod = self._torch
        transformers_mod = self._transformers
        load_options = {"local_files_only": self._local_files_only}
        self._processor = transformers_mod.AutoProcessor.from_pretrained(
            self._model_name,
            **load_options,
        )
        self._model = transformers_mod.AutoModel.from_pretrained(
            self._model_name,
            **load_options,
        )
        if self._requested_device is not None:
            self._device = self._requested_device
        elif bool(torch_mod.cuda.is_available()):
            self._device = "cuda"
        else:
            self._device = "cpu"
        self._model.to(self._device)
        self._model.eval()

    def unload(self) -> None:
        self._model = None
        self._processor = None
        gc.collect()
        if self._torch is not None and bool(self._torch.cuda.is_available()):
            self._torch.cuda.empty_cache()

    def _open_image(self, image_path: str | Path) -> Any:
        try:
            pil_image = importlib.import_module("PIL.Image")
        except ImportError as exc:
            raise GpuError("SigLIP image loading requires optional dependency 'Pillow'") from exc
        with pil_image.open(str(image_path)) as image:
            return image.convert("RGB")

    def classify_shot(self, image_path: str | Path) -> tuple[ShotType, float]:
        self.load()
        if self._model is None or self._processor is None or self._torch is None:
            raise GpuError("SigLIP backend failed to initialize")
        image = self._open_image(image_path)
        labels = [str(item) for item in _shot_prompt_labels()]
        inputs = self._processor(
            text=labels,
            images=[image],
            padding="max_length",
            truncation=True,
            return_tensors="pt",
        )
        inputs = {key: value.to(self._device) for key, value in inputs.items()}
        with self._torch.no_grad():
            outputs = self._model(**inputs)
            probabilities = outputs.logits_per_image.softmax(dim=1).flatten()
        best_index = int(probabilities.argmax().item())
        confidence = float(probabilities[best_index].item())
        prompt_label = labels[best_index]
        shot_name = prompt_label.split(":", 1)[0]
        return ShotType(shot_name), max(0.0, min(1.0, confidence))

    def embed_image(self, image_path: str | Path) -> Sequence[float]:
        self.load()
        if self._model is None or self._processor is None or self._torch is None:
            raise GpuError("SigLIP backend failed to initialize")
        image = self._open_image(image_path)
        inputs = self._processor(images=[image], return_tensors="pt")
        inputs = {key: value.to(self._device) for key, value in inputs.items()}
        with self._torch.no_grad():
            image_features = self._model.get_image_features(**inputs)
        # Transformers releases differ: some return a tensor while newer versions
        # return ``BaseModelOutputWithPooling`` from ``get_image_features``.
        pooled_features = getattr(image_features, "pooler_output", None)
        if pooled_features is not None:
            image_features = pooled_features
        if not callable(getattr(image_features, "detach", None)):
            raise GpuError(
                "SigLIP get_image_features returned neither a tensor nor a pooled tensor"
            )
        features = image_features
        return tuple(float(value) for value in features.detach().cpu().flatten().tolist())


class SiglipShotAndRagEngine:
    """Tier-A SigLIP shot classifier + float16 embedding + Visual RAG facade."""

    def __init__(
        self,
        backend: VisionEmbedderBackend | None = None,
        *,
        embedding_repository: EmbeddingRepository | None = None,
        repository: EmbeddingRepository | None = None,
        model_id: str = DEFAULT_SIGLIP_MODEL_ID,
        estimated_vram_mb: int = SIGLIP_ESTIMATED_VRAM_MB,
        embedding_dim: int = DEFAULT_EMBEDDING_DIM,
    ) -> None:
        if embedding_repository is not None and repository is not None:
            raise ValueError("Pass either 'embedding_repository' or 'repository', not both")
        if not model_id.strip():
            raise ValueError("model_id must be non-empty")
        if estimated_vram_mb < 0:
            raise ValueError(
                f"estimated_vram_mb must be >= 0, got {estimated_vram_mb}"
            )
        if embedding_dim <= 0:
            raise ValueError(f"embedding_dim must be > 0, got {embedding_dim}")
        self._backend = backend if backend is not None else TransformersSiglipBackend()
        self._repository = embedding_repository or repository
        self._model_id = model_id
        self._estimated_vram_mb = int(estimated_vram_mb)
        self._embedding_dim = int(embedding_dim)
        self._loaded = False

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def tier(self) -> GPUTier:
        return GPUTier.TIER_A_PERCEPTION

    @property
    def estimated_vram_mb(self) -> int:
        return self._estimated_vram_mb

    @property
    def embedding_dim(self) -> int:
        return self._embedding_dim

    @property
    def has_visual_rag(self) -> bool:
        """Return ``True`` when an embedding repository is attached."""
        return self._repository is not None

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    def load(self) -> None:
        if self._loaded:
            return
        self._backend.load()
        self._loaded = True

    def unload(self) -> None:
        if not self._loaded:
            return
        self._backend.unload()
        self._loaded = False

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()

    def classify_shot(self, image_path: str | Path) -> tuple[ShotType, float]:
        """Classify a capture into the seven-shot taxonomy with confidence."""

        if not str(image_path).strip():
            raise ValueError("image_path must be non-empty")
        self._ensure_loaded()
        raw_type, raw_confidence = self._backend.classify_shot(image_path)
        try:
            shot_type = raw_type if isinstance(raw_type, ShotType) else ShotType(str(raw_type))
        except ValueError as exc:
            raise ValueError(f"Unknown shot type returned by backend: {raw_type!r}") from exc
        confidence = float(raw_confidence)
        if not (0.0 <= confidence <= 1.0):
            raise ValueError(f"shot confidence must be in [0.0, 1.0], got {confidence}")
        return shot_type, confidence

    def embed_image(self, image_path: str | Path) -> bytes:
        """Return an L2-normalized, 1152-dim float16 SigLIP embedding blob."""

        if not str(image_path).strip():
            raise ValueError("image_path must be non-empty")
        self._ensure_loaded()
        raw_values = tuple(float(value) for value in self._backend.embed_image(image_path))
        if len(raw_values) != self._embedding_dim:
            raise ValueError(
                f"Backend returned a {len(raw_values)}-dim embedding; "
                f"expected {self._embedding_dim}"
            )
        normalized = l2_normalize(raw_values)
        return encode_f16_vector(normalized)

    def search_visual_rag(
        self,
        front_embedding: bytes | bytearray | memoryview | Sequence[float],
        top_k: int = 3,
        min_similarity: float = DEFAULT_VISUAL_RAG_MIN_SIMILARITY,
    ) -> list[VisualRAGMatch]:
        """Retrieve historical sold SKUs similar to ``front_embedding``."""

        if self._repository is None:
            raise GpuError(
                "SiglipShotAndRagEngine requires an EmbeddingRepository for Visual RAG"
            )
        return self._repository.search_similar_sold(
            front_embedding,
            top_k=top_k,
            min_similarity=min_similarity,
        )

    def embedding_to_values(self, blob: bytes) -> tuple[float, ...]:
        """Decode a stored float16 embedding for downstream scoring."""

        return decode_f16_vector(blob)


__all__ = [
    "DEFAULT_EMBEDDING_DIM",
    "DEFAULT_SIGLIP_HF_MODEL",
    "DEFAULT_SIGLIP_MODEL_ID",
    "DEFAULT_VISUAL_RAG_MIN_SIMILARITY",
    "SIGLIP_ESTIMATED_VRAM_MB",
    "EmbeddingRepository",
    "SiglipShotAndRagEngine",
    "SkuEmbedding",
    "TransformersSiglipBackend",
    "VisionEmbedderBackend",
    "VisualRAGMatch",
    "cosine_similarity",
    "decode_f16_vector",
    "encode_f16_vector",
    "l2_normalize",
]
