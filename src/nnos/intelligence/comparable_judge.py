"""Text-only AI relevance review for program-collected market comparables."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, cast

from nnos.intelligence.bunjang_market_pricing import (
    BunjangPriceEstimate,
    ListingStatus,
    MarketListing,
    _calculate_statistics,
)
from nnos.ledger.ai_pricing_cache_repo import AiPricingCacheRepository

MAX_COMPARABLE_JUDGE_CANDIDATES = 25
COMPARABLE_JUDGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "kept_indices": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0, "maximum": 24},
            "maxItems": MAX_COMPARABLE_JUDGE_CANDIDATES,
        },
        "rejected": {
            "type": "array",
            "maxItems": MAX_COMPARABLE_JUDGE_CANDIDATES,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "index": {"type": "integer", "minimum": 0, "maximum": 24},
                    "reason": {"type": "string", "maxLength": 160},
                },
                "required": ["index", "reason"],
            },
        },
        "confidence": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]},
    },
    "required": ["kept_indices", "rejected", "confidence"],
}


@dataclass(frozen=True, slots=True)
class ComparableJudgeResult:
    """Validated result and current-price evidence after the optional AI review."""

    estimate: BunjangPriceEstimate
    candidates: tuple[MarketListing, ...]
    applied: bool
    status: str


def comparable_judge_prompt(
    *,
    brand: str,
    model_line: str,
    style_code: str,
    category: str,
    gender_target: str,
    size: str = "",
    title: str = "",
    ocr_summary: str = "",
    candidates: Sequence[MarketListing],
) -> str:
    """Build a compact Korean prompt containing no image or listing URL content."""
    payload = [
        {"index": index, "title": item.title[:240], "price_krw": item.price}
        for index, item in enumerate(candidates[:MAX_COMPARABLE_JUDGE_CANDIDATES])
    ]
    return (
        "당신은 중고 상품 가격 산정의 텍스트 매물 검수관입니다. 이미지나 URL은 제공되지 않습니다.\n"
        "타깃과 같은 실제 브랜드, 모델/서브라인(제시된 경우), 품목, 성별/연령대의 "
        "매물만 kept_indices에 "
        "남기세요. 타 브랜드·동명이인 일반명사·다른 품목·아동/성인 혼입·보급형 라인은 제외합니다.\n"
        "동명이인 예: 타깃 SERIES/시리즈에서 노스페이스 '서밋 시리즈', 리리앤코 '라이프 시리즈', "
        "'247시리즈'는 SERIES 브랜드 매물이 아니므로 반드시 제외합니다. TIME 타깃에서 '타임세일'도 "
        "브랜드 매칭이 아닙니다. '코듀로이 워크 자켓' 타깃의 구스다운 패딩은 품목 불일치입니다.\n"
        "프리미엄 model_line/style_code가 지정되면 일반 보급형 라인을 섞지 마세요. "
        "예: MEXICO 66 NM, "
        "NIPPON MADE, PURPLE LABEL, GORE-TEX PRO, RRL. 다만 텍스트만으로 확실히 틀렸다고 판단할 수 "
        "없는 동일 브랜드·동일 품목 정상 중고품은 과도하게 제거하지 마세요.\n"
        "모든 후보를 점검해 입력 인덱스를 그대로 반환하세요. rejected에는 제외 사유를 "
        "한국어로 간결히 씁니다. "
        "제목에 타깃과 다른 브랜드명(예: 노스페이스, 리리앤코 등)이 조금이라도 보이면 "
        "예외 없이 제외하세요. JSON 외 문장은 출력하지 마세요.\n"
        "타깃: "
        + json.dumps(
            {
                "brand": brand,
                "model_line": model_line,
                "style_code": style_code,
                "category": category,
                "gender_target": gender_target,
                "size": size,
                "title": title,
                "ocr_summary": ocr_summary,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        + "\n후보: "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    )


def should_lookup_web_market_anchor(
    *,
    domestic_sample_count: int,
    market_tier: str,
    style_code: str,
    model_line: str,
    retail_price_krw: int | None,
) -> bool:
    """Gate paid web lookup strictly on fewer than three domestic comparables."""
    return domestic_sample_count < 3


def lookup_web_market_anchor_if_needed(
    client: object | None,
    *,
    domestic_sample_count: int,
    market_tier: str,
    style_code: str,
    model_line: str,
    retail_price_krw: int | None,
    brand: str,
    category: str,
    gender_target: str,
    size: str = "",
    cache: AiPricingCacheRepository | None = None,
    sku_id: str | None = None,
    force_refresh: bool = False,
) -> tuple[dict[str, object] | None, bool]:
    """Attempt the governed web anchor only when the cost-control gate opens."""
    if not should_lookup_web_market_anchor(
        domestic_sample_count=domestic_sample_count,
        market_tier=market_tier,
        style_code=style_code,
        model_line=model_line,
        retail_price_krw=retail_price_krw,
    ):
        return None, False
    lookup = getattr(client, "lookup_web_market_anchor", None)
    if not callable(lookup):
        return None, True
    try:
        result = lookup(
            brand=brand,
            model_line=model_line,
            style_code=style_code,
            category=category,
            gender_target=gender_target,
            size=size,
            cache=cache,
            sku_id=sku_id,
            force_refresh=force_refresh,
        )
    except Exception:
        return None, True
    return (result if isinstance(result, dict) else None), True


class ComparableJudge:
    """Run an optional schema-constrained, budgeted, text-only AI review."""

    def __init__(
        self,
        client: object | None,
        cache: AiPricingCacheRepository | None = None,
    ) -> None:
        self.client = client
        self.cache = cache

    def review_estimate(
        self,
        estimate: BunjangPriceEstimate,
        *,
        brand: str,
        model_line: str = "",
        style_code: str = "",
        category: str,
        gender_target: str,
        size: str = "",
        title: str = "",
        ocr_summary: str = "",
        sku_id: str | None = None,
        force_refresh: bool = False,
    ) -> ComparableJudgeResult:
        """Filter false matches, preserving program output on every AI failure."""
        candidates = tuple(
            item
            for item in (_market_listing(row, estimate.query) for row in estimate.sample_listings)
            if item is not None
        )[:MAX_COMPARABLE_JUDGE_CANDIDATES]
        candidate_count = len(candidates)
        if not candidates:
            result = replace(
                estimate,
                judge_applied=False,
                judge_status="미적용: 검수 후보 없음",
                judge_candidate_count=0,
                judge_kept_count=0,
                judge_rejected_count=0,
                judge_rejections=(),
            )
            return ComparableJudgeResult(result, (), False, result.judge_status)
        if self.client is None:
            return self._fallback(estimate, candidates, "OpenRouter 사용 불가")

        ordered = tuple(
            sorted(
                candidates,
                key=lambda item: (
                    re.sub(r"[^0-9a-z가-힣]", "", item.title.casefold()),
                    item.price,
                    item.url,
                ),
            )
        )
        candidate_payload = tuple(
            {"title": item.title, "price_krw": item.price} for item in ordered
        )
        cache_key = AiPricingCacheRepository.comparable_key(
            brand=brand,
            model_line=model_line,
            style_code=style_code,
            category=category,
            gender_target=gender_target,
            candidates=candidate_payload,
            title=title,
            ocr_summary=ocr_summary,
            size=size,
        )
        try:
            response = (
                self.cache.get_comparable_judgment(cache_key)
                if self.cache is not None and not force_refresh
                else None
            )
            if response is None:
                call_role = getattr(self.client, "call_role", None)
                if not callable(call_role):
                    return self._fallback(estimate, candidates, "검수 호출 인터페이스 없음")
                response_result = call_role(
                    "condition",
                    comparable_judge_prompt(
                        brand=brand,
                        model_line=model_line,
                        style_code=style_code,
                        category=category,
                        gender_target=gender_target,
                        size=size,
                        title=title,
                        ocr_summary=ocr_summary,
                        candidates=ordered,
                    ),
                    images=(),
                    allow_web_plugin=False,
                    max_tokens=700,
                    response_schema=COMPARABLE_JUDGE_SCHEMA,
                    extra_cache_context={"ai_pricing_cache_key": cache_key},
                    sku_id=sku_id,
                    force_refresh=force_refresh,
                )
                raw_data = getattr(response_result, "data", response_result)
                if not isinstance(raw_data, Mapping):
                    return self._fallback(estimate, candidates, "검수 응답 형식 오류")
                response = dict(raw_data)
                if self.cache is not None:
                    self.cache.save_comparable_judgment(cache_key, response, sku_id=sku_id)

            kept_indices, rejected = _validate_judgment(response, len(ordered))
            kept = tuple(ordered[index] for index in kept_indices)
            rejected_count = len(ordered) - len(kept)
            reviewed = self._recalculate(
                estimate,
                kept,
                candidate_count=candidate_count,
                rejected_count=rejected_count,
                rejected=rejected,
                confidence=str(response.get("confidence") or "LOW"),
            )
            return ComparableJudgeResult(
                reviewed,
                kept,
                True,
                reviewed.judge_status,
            )
        except Exception as exc:
            return self._fallback(
                estimate,
                candidates,
                f"AI 검수 실패: {type(exc).__name__}",
            )

    @staticmethod
    def _fallback(
        estimate: BunjangPriceEstimate,
        candidates: Sequence[MarketListing],
        reason: str,
    ) -> ComparableJudgeResult:
        result = replace(
            estimate,
            judge_applied=False,
            judge_status=f"미적용: {reason}",
            judge_candidate_count=len(candidates),
            judge_kept_count=len(candidates),
            judge_rejected_count=0,
            judge_rejections=(),
        )
        return ComparableJudgeResult(result, tuple(candidates), False, result.judge_status)

    @staticmethod
    def _recalculate(
        estimate: BunjangPriceEstimate,
        kept: Sequence[MarketListing],
        *,
        candidate_count: int,
        rejected_count: int,
        rejected: tuple[dict[str, object], ...],
        confidence: str,
    ) -> BunjangPriceEstimate:
        confidence = confidence.upper()
        if not kept:
            return BunjangPriceEstimate(
                query=estimate.query,
                source=estimate.source,
                platforms_used=estimate.platforms_used,
                raw_count=estimate.raw_count,
                outlier_count=estimate.outlier_count,
                visual_reranked=estimate.visual_reranked,
                visual_matched_count=estimate.visual_matched_count,
                avg_visual_similarity=estimate.avg_visual_similarity,
                avg_semantic_similarity=estimate.avg_semantic_similarity,
                semantic_matched_count=estimate.semantic_matched_count,
                semantic_reranked=estimate.semantic_reranked,
                judge_applied=True,
                judge_status=f"적용 ({confidence})",
                judge_candidate_count=candidate_count,
                judge_kept_count=0,
                judge_rejected_count=rejected_count,
                judge_rejections=rejected,
            )
        recalculated = _calculate_statistics(
            kept,
            query=estimate.query,
            source=estimate.source,
            platforms_used=estimate.platforms_used,
        )
        return replace(
            recalculated,
            raw_count=estimate.raw_count,
            visual_reranked=estimate.visual_reranked,
            visual_matched_count=estimate.visual_matched_count,
            avg_visual_similarity=estimate.avg_visual_similarity,
            avg_semantic_similarity=estimate.avg_semantic_similarity,
            semantic_matched_count=estimate.semantic_matched_count,
            semantic_reranked=estimate.semantic_reranked,
            judge_applied=True,
            judge_status=f"적용 ({confidence})",
            judge_candidate_count=candidate_count,
            judge_kept_count=len(kept),
            judge_rejected_count=rejected_count,
            judge_rejections=rejected,
        )


def _market_listing(row: Mapping[str, object], query: str) -> MarketListing | None:
    title = str(row.get("title") or "").strip()
    raw_price = row.get("price_krw")
    if not title or not isinstance(raw_price, int) or isinstance(raw_price, bool) or raw_price <= 0:
        return None
    raw_status = str(row.get("status") or "unknown").casefold()
    try:
        status = ListingStatus(raw_status)
    except ValueError:
        status = ListingStatus.UNKNOWN
    visual_value = row.get("visual_similarity")
    similarity = (
        float(visual_value)
        if isinstance(visual_value, int | float) and not isinstance(visual_value, bool)
        else None
    )
    updated = row.get("updated_at_ts")
    return MarketListing(
        title=title,
        price=raw_price,
        status=status,
        url=str(row.get("url") or ""),
        query=query,
        platform=str(row.get("platform") or "bunjang"),
        updated_at_ts=(
            float(updated)
            if isinstance(updated, int | float) and not isinstance(updated, bool)
            else None
        ),
        is_warehouse=row.get("is_warehouse") is True,
        thumbnail_url=str(row.get("thumbnail_url") or ""),
        visual_similarity=similarity,
        semantic_score=(
            float(cast(int | float, row.get("semantic_score")))
            if isinstance(row.get("semantic_score"), int | float)
            and not isinstance(row.get("semantic_score"), bool)
            else None
        ),
    )


def _validate_judgment(
    response: Mapping[str, object], candidate_count: int
) -> tuple[tuple[int, ...], tuple[dict[str, object], ...]]:
    raw_kept = response.get("kept_indices")
    raw_rejected = response.get("rejected")
    confidence = str(response.get("confidence") or "").upper()
    if confidence not in {"HIGH", "MEDIUM", "LOW"}:
        raise ValueError("AI judge confidence is invalid")
    if not isinstance(raw_kept, list) or not isinstance(raw_rejected, list):
        raise ValueError("AI judge response is missing required arrays")
    kept = tuple(
        dict.fromkeys(
            value
            for value in raw_kept
            if isinstance(value, int)
            and not isinstance(value, bool)
            and 0 <= value < candidate_count
        )
    )
    if len(kept) != len(raw_kept):
        raise ValueError("AI judge returned invalid or duplicate kept indices")
    rejection_by_index: dict[int, str] = {}
    for item in raw_rejected:
        if not isinstance(item, Mapping):
            raise ValueError("AI judge rejection item is malformed")
        index = item.get("index")
        reason = str(item.get("reason") or "").strip()
        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or not 0 <= index < candidate_count
            or index in kept
            or not reason
        ):
            raise ValueError("AI judge rejection index/reason is invalid")
        rejection_by_index[index] = reason[:160]
    rejected = tuple(
        {"index": index, "reason": rejection_by_index.get(index, "동급 매물로 채택되지 않음")}
        for index in range(candidate_count)
        if index not in kept
    )
    return kept, rejected


__all__ = [
    "COMPARABLE_JUDGE_SCHEMA",
    "MAX_COMPARABLE_JUDGE_CANDIDATES",
    "ComparableJudge",
    "ComparableJudgeResult",
    "comparable_judge_prompt",
    "lookup_web_market_anchor_if_needed",
    "should_lookup_web_market_anchor",
]
