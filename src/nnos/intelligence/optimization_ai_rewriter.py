"""PR-82 Stage 2: On-demand hybrid AI copy, title & hashtag rewriter for optimization proposals."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from nnos.domain.catalog_copy import build_bunjang_hashtags
from nnos.domain.entities import Sku
from nnos.domain.normalization import remove_title_color_words
from nnos.intelligence.brand_aliases import BRAND_ALIAS_TABLE, normalize_brand_key
from nnos.ledger.optimization_repo import OptimizationProposal

_MAX_TITLE_LEN = 40
_MAX_TAGS = 5
_MAX_DESC_LEN = 2_000


@dataclass(frozen=True, slots=True)
class RewriteResult:
    """Structured result of an on-demand optimization rewrite."""

    title: str
    hashtags: list[str]
    description: str
    engine: str  # "openrouter" | "local_rule_fallback"
    model: str
    summary: str


def _clean_tags(raw: object, fallback: list[str]) -> list[str]:
    if isinstance(raw, str):
        items = [t.strip().removeprefix("#") for t in raw.split(",") if t.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(t).strip().removeprefix("#") for t in raw if str(t).strip()]
    else:
        items = list(fallback)
    deduped = list(dict.fromkeys(t[:20] for t in items if t))
    return deduped[:_MAX_TAGS] if deduped else fallback[:_MAX_TAGS]


def _parse_json_object(raw_text: str) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    candidate = fenced.group(1) if fenced else text
    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start == -1 or end <= start:
            return None
        candidate = candidate[start : end + 1]
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return dict(parsed) if isinstance(parsed, Mapping) else None


class OptimizationAiRewriter:
    """Hybrid AI rewriter using OpenRouter when available with deterministic Korean fallback."""

    def __init__(
        self,
        *,
        llm_caller: Callable[[str], str] | None = None,
        model: str | None = None,
    ) -> None:
        self._llm_caller = llm_caller
        self._model = model or os.environ.get(
            "NNOS_OPTIMIZATION_AI_MODEL", "google/gemini-2.5-flash"
        )

    def rewrite(
        self,
        proposal: OptimizationProposal,
        sku: Sku,
    ) -> RewriteResult:
        """Rewrite title, hashtags, and/or description tailored to the diagnosis code."""
        diagnosis = proposal.diagnosis_code
        proposed = proposal.proposed_payload
        base_title = str(proposed.get("title") or sku.title or "").strip()
        base_desc = str(proposed.get("description") or sku.description or "").strip()
        raw_tags = proposed.get("hashtags", sku.attributes.get("hashtags", []))
        base_tags = (
            [str(t).strip() for t in raw_tags if str(t).strip()]
            if isinstance(raw_tags, (list, tuple))
            else []
        )

        # 1. Try LLM rewrite if caller or OpenRouter API key is configured
        llm_result = self._try_llm_rewrite(
            diagnosis=diagnosis,
            sku=sku,
            base_title=base_title,
            base_tags=base_tags,
            base_desc=base_desc,
            reason_text=proposal.reason_text,
        )
        if llm_result is not None:
            return llm_result

        # 2. High-precision deterministic Korean SEO & buyer-appeal fallback
        return self._deterministic_rewrite(
            diagnosis=diagnosis,
            sku=sku,
            base_title=base_title,
            base_tags=base_tags,
            base_desc=base_desc,
        )

    def _build_prompt(
        self,
        *,
        diagnosis: str,
        sku: Sku,
        base_title: str,
        base_tags: list[str],
        base_desc: str,
        reason_text: str,
    ) -> str:
        focus = {
            "LOW_EXPOSURE": (
                "검색 노출이 부족합니다. 한국어·영문 브랜드명과 핵심 아이템 키워드를 "
                "앞쪽에 배치해 40자 이내 번개장터 검색 최적화 제목과 해시태그 5개를 작성하세요."
            ),
            "LOW_CONVERSION": (
                "조회는 충분하지만 구매 전환이 낮습니다. 첫 3줄에 핵심 구매 포인트(브랜드·핏·소재·"
                "상태·추천 코디)가 바로 보이도록 신뢰감 있는 본문으로 개선하세요."
            ),
            "PRICE_RESISTANCE": (
                "가격 저항으로 찜/조회 대비 판매가 지연되고 있습니다. 가성비와 상태 장점이 "
                "돋보이도록 제목·태그·본문 도입부를 간결하게 다듬으세요."
            ),
            "SEASON_READY": (
                "제철 시즌 진입 상품입니다. 시즌 키워드와 착용 활용도를 강조해 "
                "제목과 본문 도입부를 최적화하세요."
            ),
        }.get(diagnosis, "번개장터 검색 노출과 구매 전환을 높이도록 최적화하세요.")

        return (
            "당신은 한국 중고 의류 번개장터 프로상점 MD 전문가입니다.\n"
            f"진단 유형: {diagnosis}\n"
            f"진단 사유: {reason_text}\n"
            f"목표: {focus}\n"
            "제약: 제목은 40자 이내, 색상 단어 남발 금지, 허위 정보 금지, 태그는 최대 5개.\n"
            f"현재 정보: 브랜드={sku.brand}, 카테고리={sku.category}, 사이즈={sku.size}, "
            f"소재={sku.material}, 성별={sku.gender_target}, 가격={sku.base_list_price_krw}원\n"
            f"현재 제목: {base_title}\n"
            f"현재 태그: {', '.join(base_tags)}\n"
            f"현재 본문:\n{base_desc[:900]}\n\n"
            '반드시 JSON만 반환하세요: {"title": "...", "hashtags": ["..."], "description": "..."}'
        )

    def _try_llm_rewrite(
        self,
        *,
        diagnosis: str,
        sku: Sku,
        base_title: str,
        base_tags: list[str],
        base_desc: str,
        reason_text: str,
    ) -> RewriteResult | None:
        prompt = self._build_prompt(
            diagnosis=diagnosis,
            sku=sku,
            base_title=base_title,
            base_tags=base_tags,
            base_desc=base_desc,
            reason_text=reason_text,
        )
        raw_response: str | None = None
        if self._llm_caller is not None:
            try:
                raw_response = self._llm_caller(prompt)
            except Exception:
                return None
        else:
            api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
            if not api_key:
                return None
            try:
                import httpx

                resp = httpx.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": self._model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.4,
                        "max_tokens": 700,
                    },
                    timeout=20.0,
                )
                resp.raise_for_status()
                data = resp.json()
                raw_response = str(
                    data["choices"][0]["message"]["content"]
                )
            except Exception:
                return None

        parsed = _parse_json_object(raw_response or "")
        if not parsed:
            return None

        title_raw = str(parsed.get("title") or base_title).strip()
        safe_title = remove_title_color_words(title_raw, sku.brand)[:_MAX_TITLE_LEN].strip()
        final_title = safe_title or base_title
        final_tags = _clean_tags(parsed.get("hashtags"), base_tags)
        desc_raw = str(parsed.get("description") or base_desc).strip()
        final_desc = desc_raw[:_MAX_DESC_LEN] if desc_raw else base_desc

        return RewriteResult(
            title=final_title,
            hashtags=final_tags,
            description=final_desc,
            engine="openrouter",
            model=self._model,
            summary=f"AI({self._model}) 리라이팅 완료 · {diagnosis}",
        )

    def _deterministic_rewrite(
        self,
        *,
        diagnosis: str,
        sku: Sku,
        base_title: str,
        base_tags: list[str],
        base_desc: str,
    ) -> RewriteResult:
        attrs = sku.attributes
        raw_features = attrs.get("features", [])
        features = (
            [str(item).strip() for item in raw_features if str(item).strip()]
            if isinstance(raw_features, (list, tuple))
            else []
        )
        aliases = (
            list(BRAND_ALIAS_TABLE.get(normalize_brand_key(sku.brand), ()))
            if sku.brand
            else []
        )
        korean_alias = next(
            (
                a
                for a in aliases
                if re.search(r"[가-힣]", a) and a.casefold() != sku.brand.casefold()
            ),
            "",
        )

        # Build SEO title: [size] Brand KoreanAlias Category/Core
        title = base_title
        if diagnosis in {"LOW_EXPOSURE", "SEASON_READY"}:
            size_prefix = f"[{sku.size}]" if sku.size and f"[{sku.size}]" not in base_title else ""
            parts: list[str] = []
            if size_prefix:
                parts.append(size_prefix)
            if sku.brand and sku.brand.casefold() not in base_title.casefold():
                parts.append(sku.brand)
            if korean_alias and korean_alias.casefold() not in base_title.casefold():
                parts.append(korean_alias)
            if parts:
                candidate = " ".join((*parts, base_title))
                cleaned = remove_title_color_words(candidate, sku.brand)[:_MAX_TITLE_LEN].strip()
                if cleaned:
                    title = cleaned

        # Build rich search hashtags (brand + Korean alias + category + features + gender)
        generated_tags = build_bunjang_hashtags(
            brand=sku.brand,
            category=sku.category,
            title=title,
            material=sku.material,
            features=features,
            gender_target=sku.gender_target,
        )
        merged_tags = list(
            dict.fromkeys(
                t for t in [korean_alias, *generated_tags, *base_tags] if t and t.strip()
            )
        )[:_MAX_TAGS]

        # Build structured conversion-oriented description intro
        desc = base_desc
        if diagnosis in {"LOW_CONVERSION", "PRICE_RESISTANCE", "SEASON_READY"}:
            highlights = [
                part.strip()
                for part in (
                    sku.brand,
                    sku.category.split(">")[-1] if sku.category else "",
                    f"사이즈 {sku.size}" if sku.size else "",
                    sku.material,
                    *features[:2],
                )
                if part and part.strip()
            ]
            cond_signals = attrs.get("condition_signals")
            cond_note = (
                str(cond_signals[0]).strip()
                if isinstance(cond_signals, list) and cond_signals
                else "컨디션 검수 완료"
            )
            hook = (
                "✔ 시즌 추천 · 바로 착용 가능한 컨디션"
                if diagnosis == "SEASON_READY"
                else "✔ 시세 반영 가격 조정 · 실측/상태 검수 완료"
            )
            header_block = (
                f"[핵심 구매 포인트]\n"
                f"• {' · '.join(dict.fromkeys(highlights))}\n"
                f"• 상태: {cond_note}\n"
                f"{hook}"
            )
            cleaned_body = re.sub(
                r"^\[(?:핵심 구매 포인트|구매 포인트)\][^\n]*(?:\n•[^\n]*)*(?:\n✔[^\n]*)?\n*",
                "",
                base_desc.strip(),
            ).strip()
            desc = f"{header_block}\n\n{cleaned_body}"[:_MAX_DESC_LEN].strip()

        return RewriteResult(
            title=title,
            hashtags=merged_tags,
            description=desc,
            engine="local_rule_fallback",
            model="deterministic-md-v2",
            summary=f"로컬 MD 규칙 리라이팅 완료 · {diagnosis}",
        )


__all__ = ["OptimizationAiRewriter", "RewriteResult"]
