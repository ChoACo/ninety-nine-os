"""Deterministic marketplace routing recommendations from real sales signals."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

from nnos.domain.entities import Sku


class ChannelRecommendationKind(Enum):
    BAND_DIRECT = "🟢 밴드 직행 추천"
    BAND_ROTATE = "🔄 밴드 전환 추천"
    BUNJANG_PRIMARY = "⚡ 번장 주력 추천"


@dataclass(frozen=True, slots=True)
class ChannelRecommendation:
    kind: ChannelRecommendationKind
    badge_text: str
    reason: str
    confidence: float


class BandChannelRecommender:
    """Recommend a first/next channel using list age, views, price and sold counts."""

    def recommend(
        self,
        sku: Sku,
        *,
        bunjang_listed_days: int | None = None,
        bunjang_views: int | None = None,
        band_sold_brand_stats: Mapping[str, int] | None = None,
    ) -> ChannelRecommendation:
        days = max(0, bunjang_listed_days) if bunjang_listed_days is not None else None
        views = max(0, bunjang_views) if bunjang_views is not None else None
        if days is not None and (days >= 14 or (days >= 10 and views is not None and views < 15)):
            reason = f"번개장터 등록 후 {days}일 체류"
            if views is not None and days >= 10 and views < 15:
                reason += f" · 조회 {views}회 정체"
            return self._result(ChannelRecommendationKind.BAND_ROTATE, reason, 0.9)

        price = max(0, int(sku.base_list_price_krw or 0))
        brand_count = self._brand_count(sku.brand, band_sold_brand_stats)
        band_only = sku.attributes.get("band_only") is True
        verified_brand = brand_count >= 2 and price <= 39_000
        if price <= 25_000 or band_only or verified_brand:
            reasons: list[str] = []
            if band_only:
                reasons.append("밴드 단독 상품")
            if price <= 25_000:
                reasons.append(f"저단가 {price:,}원")
            if verified_brand:
                reasons.append(f"{sku.brand} 밴드 실거래 낙찰 {brand_count}건 · {price:,}원")
            return self._result(
                ChannelRecommendationKind.BAND_DIRECT,
                " · ".join(dict.fromkeys(reasons)),
                0.88 if verified_brand else 0.82,
            )
        return self._result(
            ChannelRecommendationKind.BUNJANG_PRIMARY,
            f"중고가 상품 {price:,}원 · 번개장터 정상가 우선 운영",
            0.76,
        )

    @staticmethod
    def _brand_count(brand: str, stats: Mapping[str, int] | None) -> int:
        if not stats or not brand.strip():
            return 0
        target = brand.strip().casefold()
        return max(
            (int(count) for name, count in stats.items() if str(name).strip().casefold() == target),
            default=0,
        )

    @staticmethod
    def _result(
        kind: ChannelRecommendationKind, reason: str, confidence: float
    ) -> ChannelRecommendation:
        return ChannelRecommendation(kind, kind.value, reason, confidence)


__all__ = [
    "BandChannelRecommender",
    "ChannelRecommendation",
    "ChannelRecommendationKind",
]
