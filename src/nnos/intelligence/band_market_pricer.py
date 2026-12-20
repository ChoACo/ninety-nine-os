"""Learned pricing recommender for Naver Band based on historical sold posts."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from nnos.domain.entities import Sku, kst_now
from nnos.intelligence.band_market_parser import (
    _BAND_FEATURE_WEIGHTS,
    _LIGHT_OUTERWEAR_TOKENS,
    _PADDING_TOKENS,
    _as_kst,
    _band_feature_tags,
    _contains_any,
    _sold_price,
    brands_match,
    normalize_size,
)
from nnos.ledger.band_learning_repo import (
    BandLearningRepository,
    BandMarketPost,
)
from nnos.ledger.connection import LedgerDatabase

logger = logging.getLogger(__name__)

@dataclass(frozen=True, slots=True)
class BandPriceRecommendation:
    """Learned price plus the evidence used to reach it."""

    price_krw: int
    confidence: float
    sold_samples: int
    unsold_samples: int
    resistance_ceiling_krw: int | None
    rationale: str
    learned: bool = True


def _round_1000(amount: int) -> int:
    return int((int(amount) + 500) // 1_000) * 1_000


def _percentile_25(values: Sequence[int]) -> int | None:
    usable = sorted(int(value) for value in values if int(value) > 0)
    if not usable:
        return None
    rank = max(1, (len(usable) + 3) // 4)
    return usable[min(len(usable) - 1, rank - 1)]


def _weighted_median(values: Sequence[tuple[int, float]]) -> int:
    usable = [(int(value), max(0.0001, float(weight))) for value, weight in values if value > 0]
    if not usable:
        return 0
    usable.sort(key=lambda item: item[0])
    total = sum(weight for _value, weight in usable)
    midpoint = total / 2.0
    running = 0.0
    for value, weight in usable:
        running += weight
        if running >= midpoint:
            return value
    return usable[-1][0]


def _metadata_score(post: BandMarketPost, sku: Sku) -> float:
    brand = 1.0 if brands_match(post.brand, sku.brand) else 0.0
    category = 1.0 if post.category and post.category == sku.category else 0.0
    gender = (
        1.0
        if post.gender_target == getattr(sku.gender_target, "value", sku.gender_target)
        else 0.0
    )
    size = 1.0 if post.size and normalize_size(post.size) == normalize_size(sku.size) else 0.0
    base = 0.40 * brand + 0.25 * category + 0.20 * gender + 0.15 * size
    sku_text = " ".join(
        (
            sku.title,
            sku.description,
            sku.condition_grade,
            str(sku.attributes.get("condition") or ""),
            str(sku.attributes.get("material") or ""),
        )
    )
    sku_features = set(_band_feature_tags(sku_text))
    if not sku_features:
        return base
    total_weight = sum(_BAND_FEATURE_WEIGHTS[tag] for tag in sku_features)
    matched_weight = sum(
        _BAND_FEATURE_WEIGHTS[tag]
        for tag in sku_features.intersection(post.feature_tags)
    )
    feature_score = matched_weight / total_weight if total_weight else 0.0
    return 0.85 * base + 0.15 * feature_score


def _fallback_price(sku: Sku) -> int:
    gender = str(getattr(sku.gender_target, "value", sku.gender_target) or "").upper()
    price = {"MEN": 8_000, "WOMEN": 5_000, "KIDS": 5_000, "UNISEX": 7_000}.get(
        gender, 5_000
    )
    text = f"{sku.category} {sku.title}".casefold()
    if _contains_any(text, _PADDING_TOKENS):
        price += 5_000
    elif _contains_any(text, _LIGHT_OUTERWEAR_TOKENS):
        price += 2_000
    return _round_1000(price)


def _sku_image_path(db: LedgerDatabase, sku: Sku) -> Path | None:
    for key in (
        "representative_image_path",
        "primary_image_path",
        "thumbnail_path",
        "image_path",
        "band_thumbnail_path",
    ):
        value = sku.attributes.get(key)
        if isinstance(value, str) and value.strip():
            path = Path(value)
            if path.is_file():
                return path
    with db.read_connection() as conn:
        rows = conn.execute(
            """
            SELECT original_path, studio_path, is_primary, sort_order
            FROM sku_media WHERE sku_id = ?
            ORDER BY is_primary DESC, sort_order ASC, media_id ASC;
            """,
            (sku.sku_id,),
        ).fetchall()
    for row in rows:
        for key in ("studio_path", "original_path"):
            value = str(row[key] or "").strip()
            if value and Path(value).is_file():
                return Path(value)
    return None


class BandLearnedPricer:
    """Price a SKU from similar sold positives and unsold resistance samples."""

    def __init__(
        self,
        db: LedgerDatabase,
        *,
        embedder: object | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self.repo = BandLearningRepository(db)
        self._embedder = embedder
        self._clock = clock or kst_now
        self._cache_at: datetime | None = None
        self._cache_days = 0
        self._cache_posts: list[BandMarketPost] = []
        self._cache_vectors: dict[str, np.ndarray] = {}
        self._cache_vector_matrix: np.ndarray | None = None
        self._cache_vector_dim: int = 0
        self._sku_vectors: dict[str, np.ndarray] = {}
        self._loaded_sku_ids: set[str] = set()

    def _now(self) -> datetime:
        return _as_kst(self._clock())

    def invalidate_cache(self) -> None:
        self._cache_at = None
        self._cache_posts = []
        self._cache_vectors = {}
        self._cache_vector_matrix = None
        self._cache_vector_dim = 0
        self._sku_vectors = {}
        self._loaded_sku_ids = set()

    def _load_samples(self, days: int) -> tuple[list[BandMarketPost], dict[str, np.ndarray]]:
        now = self._now()
        if (
            self._cache_at is not None
            and self._cache_days == days
            and now - self._cache_at < timedelta(minutes=10)
        ):
            return self._cache_posts, self._cache_vectors
        posts = self.repo.list_recent_posts(days, now=now)
        vectors = {
            post_uid: vector
            for post_uid, _metadata, vector in self.repo.load_visual_index(
                days, now=now
            )
        }
        matrix: np.ndarray | None = None
        dim = 0
        for vec in vectors.values():
            if vec is not None and vec.ndim == 1 and vec.size > 0:
                dim = int(vec.size)
                break
        if dim > 0 and posts:
            mat = np.zeros((len(posts), dim), dtype=np.float32)
            for idx, post in enumerate(posts):
                vec = vectors.get(post.post_uid)
                if vec is not None and vec.size == dim:
                    mat[idx] = vec
            matrix = mat
        self._cache_at = now
        self._cache_days = days
        self._cache_posts = posts
        self._cache_vectors = vectors
        self._cache_vector_matrix = matrix
        self._cache_vector_dim = dim
        return posts, vectors

    def _load_sku_vectors(self, sku_ids: Iterable[str]) -> None:
        requested = {
            str(sku_id).strip()
            for sku_id in sku_ids
            if str(sku_id).strip() and str(sku_id).strip() not in self._loaded_sku_ids
        }
        if not requested:
            return
        ordered_ids = sorted(requested)
        loaded: dict[str, np.ndarray] = {}
        try:
            with self.db.read_connection() as conn:
                for offset in range(0, len(ordered_ids), 400):
                    batch = ordered_ids[offset : offset + 400]
                    placeholders = ", ".join("?" for _ in batch)
                    rows = conn.execute(
                        f"""
                        SELECT sku_id, vector_dim, front_embedding_f16
                        FROM sku_embeddings
                        WHERE sku_id IN ({placeholders});
                        """,
                        tuple(batch),
                    ).fetchall()
                    for row in rows:
                        try:
                            dimension = int(row["vector_dim"])
                            blob = bytes(row["front_embedding_f16"])
                            if dimension <= 0 or len(blob) != dimension * 2:
                                continue
                            vector = np.frombuffer(blob, dtype=np.float16).astype(
                                np.float32
                            )
                            if vector.size != dimension or not np.isfinite(vector).all():
                                continue
                            norm = float(np.linalg.norm(vector))
                            if norm > 0:
                                vector /= norm
                                loaded[str(row["sku_id"])] = vector
                        except (TypeError, ValueError, OverflowError):
                            logger.info(
                                "Skipping malformed cached SKU embedding for %s",
                                row["sku_id"],
                            )
        except Exception:
            logger.info("Cached SKU embeddings unavailable", exc_info=True)
        self._sku_vectors.update(loaded)
        self._loaded_sku_ids.update(requested)

    def prepare(self, skus: Iterable[Sku], *, days: int = 60) -> None:
        """Warm history and saved visual vectors before pricing a SKU batch."""
        self._load_samples(max(1, int(days)))
        self._load_sku_vectors(sku.sku_id for sku in skus)

    def recommend(
        self,
        sku: Sku,
        *,
        current_price_krw: int | None = None,
        min_price_krw: int = 3_000,
        max_price_krw: int = 20_000,
        days: int = 60,
        allow_live_embedding: bool = False,
    ) -> BandPriceRecommendation:
        """Return the learned price, or the shell baseline when history is sparse."""
        del current_price_krw, allow_live_embedding
        minimum = max(0, int(min_price_krw))
        maximum = max(minimum, int(max_price_krw))
        posts, vectors = self._load_samples(max(1, int(days)))
        if sku.sku_id not in self._loaded_sku_ids:
            self._load_sku_vectors((sku.sku_id,))
        sku_vector = self._sku_vectors.get(sku.sku_id)

        # Precompute SKU invariants once outside the O(M) posts loop
        sku_brand = sku.brand
        sku_category = sku.category
        sku_gender = getattr(sku.gender_target, "value", sku.gender_target)
        sku_norm_size = normalize_size(sku.size)
        sku_text = " ".join(
            (
                sku.title,
                sku.description,
                sku.condition_grade,
                str(sku.attributes.get("condition") or ""),
                str(sku.attributes.get("material") or ""),
            )
        )
        sku_features = set(_band_feature_tags(sku_text))
        sku_total_weight = (
            sum(_BAND_FEATURE_WEIGHTS[tag] for tag in sku_features)
            if sku_features
            else 0.0
        )

        visual_scores: np.ndarray | None = None
        if (
            sku_vector is not None
            and self._cache_vector_matrix is not None
            and sku_vector.size == self._cache_vector_dim
        ):
            visual_scores = np.clip(
                self._cache_vector_matrix @ sku_vector, -1.0, 1.0
            )

        scored: list[tuple[float, BandMarketPost]] = []
        for idx, post in enumerate(posts):
            if visual_scores is not None:
                visual = float(visual_scores[idx])
            else:
                vector = vectors.get(post.post_uid)
                visual = 0.0
                if (
                    vector is not None
                    and sku_vector is not None
                    and vector.size == sku_vector.size
                ):
                    visual = float(np.clip(np.dot(vector, sku_vector), -1.0, 1.0))

            brand_m = 1.0 if brands_match(post.brand, sku_brand) else 0.0
            cat_m = 1.0 if post.category and post.category == sku_category else 0.0
            gen_m = 1.0 if post.gender_target == sku_gender else 0.0
            size_m = (
                1.0
                if post.size and normalize_size(post.size) == sku_norm_size
                else 0.0
            )
            base_m = 0.40 * brand_m + 0.25 * cat_m + 0.20 * gen_m + 0.15 * size_m
            if sku_features and sku_total_weight > 0.0:
                matched_w = sum(
                    _BAND_FEATURE_WEIGHTS[tag]
                    for tag in sku_features.intersection(post.feature_tags)
                )
                meta_score = 0.85 * base_m + 0.15 * (matched_w / sku_total_weight)
            else:
                meta_score = base_m

            similarity = 0.60 * visual + 0.40 * meta_score
            if similarity > 0:
                scored.append((similarity, post))
        sold_samples = [
            (similarity, post)
            for similarity, post in sorted(scored, key=lambda item: -item[0])
            if post.is_sold
        ][:10]
        unsold_samples = [
            (similarity, post)
            for similarity, post in sorted(scored, key=lambda item: -item[0])
            if not post.is_sold
        ][:10]
        if len(sold_samples) < 2:
            fallback = _fallback_price(sku)
            price = max(minimum, min(maximum, _round_1000(fallback)))
            return BandPriceRecommendation(
                price_krw=price,
                confidence=0.25,
                sold_samples=len(sold_samples),
                unsold_samples=len(unsold_samples),
                resistance_ceiling_krw=None,
                rationale=(
                    "밴드학습 폴백: 유사 판매 표본 부족 · "
                    f"shell 기준 {fallback:,}원 → {price:,}원"
                ),
                learned=False,
            )

        sold_estimate = _weighted_median(
            [(_sold_price(post), similarity) for similarity, post in sold_samples]
        )
        resistance = _percentile_25(
            [post.list_price_krw for _similarity, post in unsold_samples]
        )
        price = sold_estimate
        adjusted = False
        if resistance is not None and price >= resistance:
            gap = price - resistance
            drop = 2_000 if gap >= 3_000 else 1_000
            price = max(minimum, resistance - drop)
            adjusted = True
        price = max(minimum, min(maximum, _round_1000(price)))
        confidence = min(
            0.95,
            0.60 + 0.05 * min(len(sold_samples), 5) + 0.03 * min(len(unsold_samples), 3),
        )
        rationale_parts = [
            "밴드학습",
            f"유사판매 {len(sold_samples)}건 중앙 {sold_estimate:,}원",
        ]
        if resistance is not None:
            rationale_parts.append(f"미판매 저항선 {resistance:,}원")
        if adjusted:
            rationale_parts.append("저항선 아래로 자동 하향")
        rationale_parts.append(f"→ {price:,}원")
        return BandPriceRecommendation(
            price_krw=price,
            confidence=round(confidence, 3),
            sold_samples=len(sold_samples),
            unsold_samples=len(unsold_samples),
            resistance_ceiling_krw=resistance,
            rationale=" · ".join(rationale_parts),
            learned=True,
        )

    price_for = recommend
