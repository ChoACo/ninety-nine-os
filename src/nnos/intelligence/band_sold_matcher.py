"""Conservative hybrid matching of BAND posts against known OS inventory."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from nnos.domain.entities import Sku
from nnos.domain.normalization import normalize_exact_match_title
from nnos.intelligence.band_market_learner import (
    BandHistoryCollector,
    brands_match,
    normalize_size,
)
from nnos.ledger.band_learning_repo import BandLearningRepository, BandMarketPost
from nnos.ledger.connection import LedgerDatabase


@dataclass(frozen=True, slots=True)
class BandSoldMatchCandidate:
    """One BAND post that may represent a still-active SKU."""

    sku_id: str
    sku_title: str
    brand: str
    size: str
    post_uid: str
    post_url: str
    post_text: str
    thumbnail_path: str
    visual_similarity: float
    text_similarity: float
    combined_similarity: float
    tier: str
    rationale: str
    sku_image_path: str = ""
    account_id: str = "default"

    @property
    def match_tier(self) -> str:
        return self.tier


_SAME_DAY_TAG = re.compile(r"\[\s*당일\s*발송\s*\]", re.IGNORECASE)
_TITLE_TOKEN_SPLIT = re.compile(r"[\s\[\](){}<>·,.\-_/|:]+")


def _post_title(post: BandMarketPost) -> str:
    for line in str(post.body_text or "").splitlines():
        normalized = normalize_exact_match_title(line)
        if normalized:
            return normalized
    return ""


def _sku_title(sku: Sku) -> str:
    return normalize_exact_match_title(_SAME_DAY_TAG.sub(" ", str(sku.title or "")))


def _title_tokens(value: str) -> set[str]:
    return {
        token
        for token in _TITLE_TOKEN_SPLIT.split(value.casefold())
        if len(token) >= 2 and not token.isdigit()
    }


def _title_similarity(post_title: str, sku_title: str) -> float:
    """Exact/contained titles score high; otherwise use SKU-token coverage."""
    if not post_title or not sku_title:
        return 0.0
    if post_title == sku_title:
        return 1.0
    if post_title in sku_title or sku_title in post_title:
        return 0.9
    post_tokens = _title_tokens(post_title)
    sku_tokens = _title_tokens(sku_title)
    if not post_tokens or not sku_tokens:
        return 0.0
    return float(min(1.0, len(post_tokens & sku_tokens) / len(sku_tokens)))


def _text_similarity(post: BandMarketPost, sku: Sku) -> float:
    score = 0.0
    if post.brand and brands_match(post.brand, sku.brand):
        score += 0.55
    if post.size and normalize_size(post.size) == normalize_size(sku.size):
        score += 0.30
    post_words = {word.casefold() for word in post.body_text.split() if len(word) >= 2}
    sku_words = {word.casefold() for word in f"{sku.brand} {sku.title}".split() if len(word) >= 2}
    if post_words and sku_words:
        score += 0.15 * len(post_words & sku_words) / max(1, len(sku_words))
    return float(np.clip(score, 0.0, 1.0))


def _vector(value: object, dimension: int) -> np.ndarray | None:
    if value is None:
        return None
    try:
        if isinstance(value, (bytes, bytearray, memoryview)):
            vector = np.frombuffer(bytes(value), dtype=np.float32)
        else:
            vector = np.asarray(value, dtype=np.float32).reshape(-1)
    except (TypeError, ValueError):
        return None
    if vector.size != dimension or not np.isfinite(vector).all():
        return None
    norm = float(np.linalg.norm(vector))
    return vector / norm if norm > 0 else None


class BandSoldMatcher:
    """Compare recent own posts against OS products; never performs mutations."""

    def __init__(
        self,
        db: LedgerDatabase,
        *,
        collector: BandHistoryCollector | None = None,
        embedder: object | None = None,
    ) -> None:
        self.db = db
        self.repo = BandLearningRepository(db)
        self.collector = collector
        self.embedder = embedder

    def find_candidates(
        self,
        skus: list[Sku],
        posts: list[BandMarketPost] | None = None,
        *,
        visual_vectors: dict[str, np.ndarray] | None = None,
        sku_vectors: dict[str, np.ndarray] | None = None,
        minimum_visual: float = 0.70,
    ) -> list[BandSoldMatchCandidate]:
        """Return ranked candidates using visual, text, and title-only evidence."""
        candidates_posts = list(posts) if posts is not None else self.repo.list_recent_posts(
            30, only_own=True
        )
        vectors = (
            visual_vectors if visual_vectors is not None else self._safe_visual_vectors()
        )
        own_vectors = (
            sku_vectors if sku_vectors is not None else self._safe_sku_vectors(skus)
        )
        results: list[BandSoldMatchCandidate] = []
        for post in candidates_posts:
            # Do not offer a live/unsold own post as a sold match. The collector's
            # bid/winner verdict is intentionally conservative (comments only).
            if not post.is_own_post or not post.is_sold:
                continue
            post_vector = vectors.get(post.post_uid)
            post_title = _post_title(post)
            for sku in skus:
                sku_vector = own_vectors.get(sku.sku_id)
                visual = 0.0
                if post_vector is not None and sku_vector is not None:
                    left = _vector(post_vector, len(post_vector))
                    right = _vector(sku_vector, len(post_vector))
                    if left is not None and right is not None:
                        visual = float(np.clip(np.dot(left, right), -1.0, 1.0))
                text = _text_similarity(post, sku)
                brand_ok = bool(post.brand and brands_match(post.brand, sku.brand))
                size_ok = bool(
                    post.size
                    and normalize_size(post.size) == normalize_size(sku.size)
                )
                title_sim = _title_similarity(post_title, _sku_title(sku))
                if visual > 0:
                    combined = 0.70 * max(0.0, visual) + 0.30 * text
                    if visual >= 0.95 and brand_ok and size_ok:
                        tier = "HIGH"
                    elif visual >= minimum_visual and combined >= 0.70:
                        tier = "MEDIUM"
                    else:
                        continue
                    rationale = (
                        f"시각 {visual:.1%} · 연관어 {text:.1%} · 종합 {combined:.1%}"
                        + (" · 브랜드/사이즈 일치" if brand_ok and size_ok else "")
                    )
                elif title_sim >= 0.65:
                    # No usable image vector: title agreement alone is enough.
                    combined = title_sim
                    tier = "HIGH"
                    rationale = (
                        f"제목 일치 {title_sim:.1%} · 연관어 {text:.1%}"
                        + (" · 브랜드/사이즈 일치" if brand_ok and size_ok else "")
                    )
                elif brand_ok and size_ok and title_sim >= 0.45:
                    combined = title_sim
                    tier = "MEDIUM"
                    rationale = (
                        f"브랜드·사이즈·제목 일치 {title_sim:.1%} · 연관어 {text:.1%}"
                    )
                else:
                    continue
                results.append(
                    BandSoldMatchCandidate(
                        sku_id=sku.sku_id,
                        sku_title=sku.title,
                        brand=sku.brand,
                        size=sku.size,
                        post_uid=post.post_uid,
                        post_url=post.post_url,
                        post_text=post.body_text,
                        thumbnail_path=post.thumbnail_path,
                        visual_similarity=visual,
                        text_similarity=text,
                        combined_similarity=combined,
                        tier=tier,
                        rationale=rationale,
                        sku_image_path=(
                            self._sku_image_path(sku.sku_id)
                            if hasattr(self, "db")
                            else ""
                        ),
                        account_id=post.account_id,
                    )
                )
        results.sort(
            key=lambda item: (
                item.tier != "HIGH",
                -item.combined_similarity,
                item.sku_id,
                item.post_uid,
            )
        )
        # One best post per SKU; repeated duplicates should not inflate actions.
        unique: dict[str, BandSoldMatchCandidate] = {}
        for candidate in results:
            unique.setdefault(candidate.sku_id, candidate)
        return list(unique.values())

    def collect_and_match(
        self,
        skus: list[Sku],
        *,
        background: bool = True,
        progress_callback=None,
    ) -> list[BandSoldMatchCandidate]:
        collector = self.collector or BandHistoryCollector(self.db)
        posts = collector.collect_own_posts(
            accounts=("default", "slot2"),
            days=30,
            background=background,
            progress_callback=progress_callback,
        )
        return self.find_candidates(skus, posts)

    def _safe_visual_vectors(self) -> dict[str, np.ndarray]:
        from nnos.gpu.visual_embedder import is_local_siglip_disabled, is_server_learning_disabled

        if self.embedder is None and (
            is_local_siglip_disabled() or is_server_learning_disabled()
        ):
            return {}
        try:
            return {
                uid: vector
                for uid, _metadata, vector in self.repo.load_visual_index(30)
            }
        except Exception:
            return {}

    def _safe_sku_vectors(self, skus: list[Sku]) -> dict[str, np.ndarray]:
        """Never let an unavailable image model block text/title matching."""
        from nnos.gpu.visual_embedder import is_local_siglip_disabled, is_server_learning_disabled

        if self.embedder is None and (
            is_local_siglip_disabled() or is_server_learning_disabled()
        ):
            return {}
        try:
            return self._embed_sku_images(skus)
        except Exception:
            return {}

    def _embed_sku_images(self, skus: list[Sku]) -> dict[str, np.ndarray]:
        from PIL import Image

        paths: list[tuple[str, Path]] = []
        with self.db.read_connection() as conn:
            for sku in skus:
                rows = conn.execute(
                    "SELECT original_path, studio_path FROM sku_media "
                    "WHERE sku_id = ? ORDER BY is_primary DESC, sort_order ASC;",
                    (sku.sku_id,),
                ).fetchall()
                path = next(
                    (
                        Path(str(row[key]))
                        for row in rows
                        for key in ("studio_path", "original_path")
                        if row[key] and Path(str(row[key])).is_file()
                    ),
                    None,
                )
                if path is not None:
                    paths.append((sku.sku_id, path))
        if not paths:
            return {}
        from nnos.gpu.visual_embedder import LocalSiglipVisualEmbedder

        embedder = self.embedder or LocalSiglipVisualEmbedder()
        vectors: dict[str, np.ndarray] = {}
        try:
            for offset in range(0, len(paths), 32):
                batch = paths[offset : offset + 32]
                images = []
                sku_ids = []
                for sku_id, path in batch:
                    try:
                        with Image.open(path) as image:
                            images.append(image.convert("RGB").copy())
                        sku_ids.append(sku_id)
                    except Exception:
                        continue
                if not images:
                    continue
                encoded = embedder.embed_images(images)
                vectors.update(
                    {
                        sku_id: np.asarray(encoded[index], dtype=np.float32)
                        for index, sku_id in enumerate(sku_ids)
                        if index < len(encoded)
                    }
                )
            return vectors
        finally:
            unload = getattr(embedder, "unload", None)
            if callable(unload):
                unload()

    def _sku_image_path(self, sku_id: str) -> str:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT original_path, studio_path FROM sku_media "
                "WHERE sku_id = ? ORDER BY is_primary DESC, sort_order ASC;",
                (sku_id,),
            ).fetchall()
        for row in rows:
            for key in ("studio_path", "original_path"):
                value = str(row[key] or "")
                if value and Path(value).is_file():
                    return value
        return ""


__all__ = ["BandSoldMatchCandidate", "BandSoldMatcher"]
