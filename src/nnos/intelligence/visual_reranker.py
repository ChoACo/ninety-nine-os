"""Local image-based marketplace reranking with SQLite-backed vector reuse."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast
from urllib.request import Request, urlopen

import numpy as np
from PIL import Image, UnidentifiedImageError

from nnos.gpu.visual_embedder import (
    FALLBACK_VISUAL_MODEL,
    FallbackVisualEmbedder,
    LocalSiglipVisualEmbedder,
    VisualEmbedder,
)
from nnos.ledger.visual_vector_repo import VisualVectorRepository

logger = logging.getLogger(__name__)
MAX_THUMBNAIL_BYTES = 1_048_576
MAX_VISUAL_CANDIDATES = 80
MAX_IMAGE_PIXELS = 20_000_000
THUMBNAIL_TIMEOUT_SECONDS = 2.5


class VisualListing(Protocol):
    """The subset of normalized market listing fields needed for ranking."""

    thumbnail_url: str
    visual_similarity: float | None


_ListingT = TypeVar("_ListingT")


def thumbnail_vector_key(thumbnail_url: str) -> str:
    """Hash an exact thumbnail URL for stable and private cache identity."""
    return hashlib.sha256(thumbnail_url.encode("utf-8")).hexdigest()


class VisualMarketReranker:
    """Download uncached thumbnails in memory and rank candidates locally."""

    def __init__(
        self,
        vector_repository: VisualVectorRepository,
        *,
        embedder: VisualEmbedder | None = None,
        max_workers: int = 8,
    ) -> None:
        self.vector_repository = vector_repository
        self.embedder = embedder or LocalSiglipVisualEmbedder()
        self.max_workers = max(1, min(8, int(max_workers)))

    def rerank(
        self,
        reference_image_path: str | Path | None,
        listings: Sequence[_ListingT],
    ) -> tuple[list[_ListingT], bool, int, float | None]:
        """Attach similarities, filter strong visual mismatches, and summarize."""
        if not reference_image_path or not listings:
            return list(listings), False, 0, None
        source = Path(reference_image_path)
        if not source.is_file():
            return list(listings), False, 0, None

        bounded = list(listings[:MAX_VISUAL_CANDIDATES])
        overflow = list(listings[MAX_VISUAL_CANDIDATES:])
        url_by_key: dict[str, str] = {}
        listing_keys: dict[int, str] = {}
        for index, item in enumerate(bounded):
            url = str(cast(VisualListing, item).thumbnail_url or "").strip()
            if not url.startswith(("http://", "https://")):
                continue
            key = thumbnail_vector_key(url)
            url_by_key.setdefault(key, url)
            listing_keys[index] = key
        if not url_by_key:
            return list(listings), False, 0, None

        similarities: dict[str, float] = {}
        reference: Image.Image | None = None
        try:
            with Image.open(source) as opened:
                if opened.width * opened.height > MAX_IMAGE_PIXELS:
                    raise ValueError("Reference image exceeds the visual pixel limit")
                reference = opened.convert("RGB")
            model_id = self._model_id()
            vectors = self.vector_repository.get_vectors(tuple(url_by_key), model_id)
            if model_id != FALLBACK_VISUAL_MODEL:
                fallback_vectors = self.vector_repository.get_vectors(
                    tuple(key for key in url_by_key if key not in vectors),
                    FALLBACK_VISUAL_MODEL,
                )
                if not vectors and fallback_vectors:
                    vectors = fallback_vectors
                    if isinstance(self.embedder, LocalSiglipVisualEmbedder):
                        self.embedder = FallbackVisualEmbedder()

            missing_keys = [key for key in url_by_key if key not in vectors]
            downloaded = (
                self._download_images({key: url_by_key[key] for key in missing_keys})
                if missing_keys
                else {}
            )
            downloaded_keys = list(downloaded)
            image_batch = [reference, *(downloaded[key] for key in downloaded_keys)]
            encoded = np.asarray(self.embedder.embed_images(image_batch), dtype=np.float32)
            if encoded.ndim != 2 or encoded.shape[0] != len(image_batch):
                raise ValueError("Visual embedder returned an invalid batch shape")
            reference_vector = self._normalize(encoded[0])
            actual_model_id = self._model_id()
            pending: dict[str, np.ndarray] = {}
            for offset, key in enumerate(downloaded_keys, start=1):
                candidate_vector = self._normalize(encoded[offset])
                if candidate_vector.size != reference_vector.size:
                    continue
                vectors[key] = candidate_vector
                pending[key] = candidate_vector
            if pending:
                self.vector_repository.upsert_vectors(pending, actual_model_id)

            for key, candidate_vector in vectors.items():
                if candidate_vector.size != reference_vector.size:
                    continue
                similarity = float(np.dot(reference_vector, self._normalize(candidate_vector)))
                similarities[key] = min(1.0, max(0.0, similarity))
        except (OSError, ValueError, UnidentifiedImageError) as exc:
            logger.debug("Visual market reranking skipped: %s", exc)
        except Exception as exc:
            logger.warning("Visual market reranking failed safely: %s", exc)
        finally:
            if reference is not None:
                reference.close()
            try:
                self.embedder.unload()
            except Exception as exc:
                logger.debug("Visual embedder unload failed safely: %s", exc)

        annotated: list[_ListingT] = []
        for index, item in enumerate(bounded):
            listing_key = listing_keys.get(index)
            score = similarities.get(listing_key) if listing_key is not None else None
            annotated.append(cast(_ListingT, replace(cast(Any, item), visual_similarity=score)))

        matched_scores: list[float] = []
        for item in annotated:
            score = cast(VisualListing, item).visual_similarity
            if score is not None:
                matched_scores.append(score)
        if len(matched_scores) >= 5 and sum(score >= 0.55 for score in matched_scores) >= 5:
            annotated = [
                item
                for item in annotated
                if self._passes_visual_filter(item)
            ]
        overflow = [
            cast(_ListingT, replace(cast(Any, item), visual_similarity=None))
            for item in overflow
        ]
        final_listings = [*annotated, *overflow]
        retained_scores: list[float] = []
        for item in annotated:
            score = cast(VisualListing, item).visual_similarity
            if score is not None:
                retained_scores.append(score)
        if not retained_scores:
            return final_listings, False, 0, None
        average = float(sum(retained_scores) / len(retained_scores))
        return final_listings, True, len(retained_scores), average

    def _model_id(self) -> str:
        return str(getattr(self.embedder, "model_id", "injected-visual-embedder-v1"))

    @staticmethod
    def _passes_visual_filter(item: object) -> bool:
        score = cast(VisualListing, item).visual_similarity
        return score is None or score >= 0.48

    @staticmethod
    def _normalize(vector: np.ndarray) -> np.ndarray:
        normalized = np.asarray(vector, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(normalized))
        if not np.isfinite(norm) or norm <= 0:
            raise ValueError("Visual embedder returned an empty vector")
        return normalized / norm

    def _download_images(self, urls: dict[str, str]) -> dict[str, Image.Image]:
        """Fetch at most one MiB per URL concurrently, without temporary files."""
        if not urls:
            return {}
        images: dict[str, Image.Image] = {}
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = {
                executor.submit(self._download_one, url): key for key, url in urls.items()
            }
            for future in as_completed(futures):
                key = futures[future]
                try:
                    image = future.result()
                except Exception as exc:
                    logger.debug("Thumbnail download skipped for %s: %s", key, exc)
                    continue
                if image is not None:
                    images[key] = image
        return images

    @staticmethod
    def _download_one(url: str) -> Image.Image | None:
        request = Request(
            url,
            headers={"User-Agent": "NinetyNineOS/2.1 local-visual-reranker"},
            method="GET",
        )
        with urlopen(request, timeout=THUMBNAIL_TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_THUMBNAIL_BYTES + 1)
        if not raw or len(raw) > MAX_THUMBNAIL_BYTES:
            return None
        with Image.open(BytesIO(raw)) as opened:
            if opened.width * opened.height > MAX_IMAGE_PIXELS:
                return None
            return opened.convert("RGB")


__all__ = [
    "MAX_THUMBNAIL_BYTES",
    "MAX_IMAGE_PIXELS",
    "MAX_VISUAL_CANDIDATES",
    "THUMBNAIL_TIMEOUT_SECONDS",
    "VisualMarketReranker",
    "thumbnail_vector_key",
]
