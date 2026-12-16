"""Deterministic marketplace query construction from canonical catalog fields."""

from __future__ import annotations

import re
from dataclasses import dataclass

from nnos.domain.enums import GenderTarget
from nnos.intelligence.brand_aliases import BRAND_ALIAS_TABLE, normalize_brand_key

_BRAND_ALIASES = BRAND_ALIAS_TABLE
_INVALID_STYLE_CODE_TOKENS = frozenset({
    "N/A",
    "NA",
    "NONE",
    "NULL",
    "UNKNOWN",
    "TBD",
    "FREE",
    "없음",
    "미상",
    "미확인",
    "확인필요",
    "확인 필요",
})
_SYNTHETIC_STYLE_CODE_RE = re.compile(r"^[A-Z]{2,12}-[A-Z]{2,4}-0{2,3}[1-9]$")


def sanitize_style_code(style_code: object, *, brand: str = "") -> str:
    """Return a real alphanumeric style code, or '' for placeholders like N/A."""
    raw = re.sub(r"\s+", " ", str(style_code or "")).strip()
    if not raw:
        return ""
    compact = raw.replace(" ", "").upper()
    if raw.upper() in _INVALID_STYLE_CODE_TOKENS or compact in _INVALID_STYLE_CODE_TOKENS:
        return ""
    if len(compact) < 4 or not re.search(r"[0-9]", compact):
        return ""
    if _SYNTHETIC_STYLE_CODE_RE.fullmatch(compact):
        brand_key = re.sub(r"[^A-Z]", "", str(brand or "").upper())
        prefix = compact.split("-", 1)[0]
        if not brand_key or prefix == brand_key or prefix in brand_key:
            return ""
    return raw
_MODEL_STOPWORDS = frozenset(
    "남성 여성 키즈 주니어 공용 신발 스니커즈 운동화 자켓 재킷 코트 패딩 다운 "
    "셔츠 티셔츠 바지 팬츠 가방 모자 브랜드 상품 정품 새상품 상태 사이즈 mm cm "
    "xs s m l xl xxl free onitsuka tiger 오니츠카타이거 nike adidas new balance".split()
)


def extract_model_line(title: str, *, brand: str = "", category: str = "") -> str:
    """Extract recognizable model tokens from a listing title deterministically."""
    text = re.sub(r"\s+", " ", str(title or "")).strip()
    if not text:
        return ""
    excluded = set(_MODEL_STOPWORDS)
    for value in (brand, category):
        excluded.update(re.findall(r"[0-9A-Za-z가-힣]+", str(value or "").casefold()))
    excluded.update(re.findall(r"\b\d{2,3}(?:mm|cm)?\b", text.casefold()))
    # Keep known model spellings even where Korean spacing varies.
    known = re.findall(
        r"(?i)(?:MEXICO\s*66(?:\s*NM)?|멕시코\s*66|파브레|세라노|슬립온|"
        r"코듀로이\s*워크|XT-6|눕시|\b992\b|\b990v?\d\b)",
        text,
    )
    if known:
        return " ".join(
            dict.fromkeys(
                re.sub(r"\s+", "", item) if item.strip().startswith("멕시코") else item.strip()
                for item in known
            )
        )
    tokens = re.findall(r"[0-9A-Za-z가-힣]+(?:[-'][0-9A-Za-z가-힣]+)*", text)
    candidates = [
        token
        for token in tokens
        if token.casefold() not in excluded and not re.fullmatch(r"\d+(?:mm|cm)?", token, re.I)
    ]
    return " ".join(candidates[:4])


@dataclass(frozen=True, slots=True)
class DeterministicQuerySet:
    """Stable query variants; empty variants are omitted from ``queries``."""

    style_query: str
    primary_korean_query: str
    primary_english_query: str
    model_korean_query: str = ""
    model_english_query: str = ""

    @property
    def queries(self) -> tuple[str, ...]:
        """Return unique query strings in deterministic priority order."""
        return tuple(
            dict.fromkeys(
                query
                for query in (
                    self.style_query,
                    self.model_korean_query,
                    self.model_english_query,
                    self.primary_korean_query,
                    self.primary_english_query,
                )
                if query
            )
        )


class DeterministicQueryBuilder:
    """Build stable marketplace searches without using LLM-generated prose."""

    @staticmethod
    def _clean(value: object) -> str:
        return re.sub(r"\s+", " ", str(value or "")).strip()

    @classmethod
    def _brand_spellings(cls, canonical_brand: str) -> tuple[str, str]:
        brand = cls._clean(canonical_brand)
        key = normalize_brand_key(brand)
        if key in _BRAND_ALIASES:
            return _BRAND_ALIASES[key]
        parts = [part.strip() for part in brand.split("/") if part.strip()]
        if len(parts) > 1:
            korean_part = next((part for part in parts if re.search(r"[가-힣]", part)), "")
            english_part = next((part for part in parts if re.search(r"[A-Za-z]", part)), "")
            if korean_part and english_part:
                return korean_part, english_part
        for korean, english in _BRAND_ALIASES.values():
            if normalize_brand_key(korean) == key:
                return korean, english
        if re.search(r"[가-힣]", brand):
            return brand, ""
        return brand, brand

    @classmethod
    def build(
        cls,
        canonical_brand: str,
        core_category: str,
        gender_target: GenderTarget | str,
        style_code: str = "",
        model_line: str = "",
        title: str = "",
        size: str = "",
    ) -> DeterministicQuerySet:
        """Return style, Korean, and English variants in a fixed order.

        Gender is only included for kids and women, where it materially narrows
        otherwise ambiguous category queries.  The caller supplies canonical
        brand and category values; no titles, features, or free-form LLM text are
        read by this builder.
        """
        korean_brand, english_brand = cls._brand_spellings(canonical_brand)
        category = cls._clean(core_category)
        target_value = str(getattr(gender_target, "value", gender_target) or "").upper()
        gender_prefix = {
            GenderTarget.KIDS.value: "키즈",
            GenderTarget.WOMEN.value: "여성",
        }.get(target_value, "")
        del size  # Never inject exact size strings into search queries; it destroys recall.
        korean_query = " ".join(
            part for part in (korean_brand, gender_prefix, category) if part
        )
        english_query = " ".join(
            part for part in (english_brand, gender_prefix, category) if part
        )
        code = sanitize_style_code(style_code, brand=canonical_brand)
        style_query = (
            " ".join(part for part in (korean_brand or english_brand, code) if part)
            if code
            else ""
        )
        if english_query.casefold() == korean_query.casefold():
            english_query = ""
        model = cls._clean(model_line) or extract_model_line(
            title, brand=canonical_brand, category=core_category
        )
        model_korean_query = (
            " ".join(part for part in (korean_brand, gender_prefix, model, category) if part)
            if model
            else ""
        )
        model_english_query = (
            " ".join(part for part in (english_brand, gender_prefix, model, category) if part)
            if model and english_brand
            else ""
        )
        return DeterministicQuerySet(
            style_query=style_query,
            primary_korean_query=korean_query,
            primary_english_query=english_query,
            model_korean_query=model_korean_query,
            model_english_query=model_english_query,
        )


__all__ = [
    "DeterministicQueryBuilder",
    "DeterministicQuerySet",
    "extract_model_line",
    "sanitize_style_code",
]
