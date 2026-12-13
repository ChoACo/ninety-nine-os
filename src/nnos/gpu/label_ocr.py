"""Tier-A local label / care-label OCR parsing and zero-cost Band bypass facts.

The parser is intentionally deterministic and dependency-free. It reuses the
canonical brand, size, and audience guardrail rules from :mod:`nnos.domain.normalization`
and can combine raw OCR strings with high-confidence Visual RAG history
(``cosine_similarity >= 0.92``). When brand, size, and category are all confirmed,
``LocalLabelFacts.can_skip_paid_ai_for_band`` becomes ``True`` so the intake flow can
register the listing on Naver Band without spending a single OpenRouter dollar.
"""

from __future__ import annotations

import gc
import importlib
import importlib.util
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from nnos.domain.categories import is_size_exempt_category
from nnos.domain.enums import GenderTarget
from nnos.domain.normalization import (
    _BRAND_ALIASES,
    canonical_brand,
    enforce_audience_guardrail,
    normalize_size,
)
from nnos.gpu.shot_and_rag import VisualRAGMatch
from nnos.gpu.vram_orchestrator import GpuError, GPUTier

logger = logging.getLogger(__name__)

DEFAULT_PADDLE_MODEL_ID: str = "paddleocr_ppocr_v5"
PADDLE_ESTIMATED_VRAM_MB: int = 700
HIGH_CONFIDENCE_RAG_SIMILARITY: float = 0.92


class PaddleOcrUnavailableError(GpuError):
    """Raised when the optional ``paddleocr`` package is not installed."""


_UNKNOWN_FIELD_VALUES: frozenset[str] = frozenset(
    {
        "",
        "확인 필요",
        "확인바람",
        "미확인",
        "미상",
        "기타",
        "unknown",
        "n/a",
        "na",
        "none",
        "null",
        "-",
    }
)

# ``KID MOHAIR`` / ``BABY CASHMERE`` are luxury yarn names, not audiences.
_MASKED_FIBER_PHRASE_RE = re.compile(
    r"\b(?:KID\s*(?:MOHAIR|SKIN|LEATHER)|BABY\s*(?:ALPACA|CASHMERE|LAMBSWOOL))\b|"
    r"키드\s*(?:모헤어|스킨)|베이비\s*(?:알파카|캐시미어)",
    re.IGNORECASE,
)

_BRAND_LABEL_RE = re.compile(
    r"(?:BRAND|브랜드|상표)\s*[:：]?\s*"
    r"([^\n|]{2,60})",
    re.IGNORECASE,
)

_DOMAIN_BRAND_ALIASES: tuple[str, ...] = tuple(
    alias
    for aliases, canonical in _BRAND_ALIASES
    for alias in (*aliases, canonical)
)
_EXTRA_BRAND_ALIASES: tuple[str, ...] = (
    "BARBOUR",
    "CANADA GOOSE",
    "THE NORTH FACE",
    "NORTH FACE",
    "PATAGONIA",
    "ARC'TERYX",
    "ARCTERYX",
    "NIKE",
    "ADIDAS",
    "NEW BALANCE",
    "POLO RALPH LAUREN",
    "RALPH LAUREN",
    "DESCENTE",
    "NEPA",
    "KOLON SPORT",
    "BLACK YAK",
    "LEVI'S",
    "UNIQLO",
    "ZARA",
    "COS",
    "MAX MARA",
    "WEEKEND MAX MARA",
    "LORO PIANA",
    "BRUNELLO CUCINELLI",
    "BEANPOLE",
    "KENZO",
    "MISSONI",
    "BURBERRY",
    "MONCLER",
    "STONE ISLAND",
    "THOM BROWNE",
    "MAISON MARGIELA",
    "ACNE STUDIOS",
    "WOOYOUNGMI",
    "JUUN.J",
    "AMI",
    "A.P.C.",
    "HERMES",
    "CHANEL",
    "GUCCI",
    "PRADA",
    "DIOR",
    "CELINE",
    "LOEWE",
    "BOTTEGA VENETA",
    "BALENCIAGA",
    "SAINT LAURENT",
    "나이키",
    "아디다스",
    "데상트",
    "노스페이스",
    "파타고니아",
    "아크테릭스",
    "유니클로",
    "자라",
    "코스",
    "빈폴",
    "겐조",
    "미소니",
    "막스마라",
    "로로피아나",
    "브루넬로쿠치넬리",
)
_KNOWN_BRAND_ALIASES: tuple[str, ...] = tuple(
    dict.fromkeys((*_DOMAIN_BRAND_ALIASES, *_EXTRA_BRAND_ALIASES))
)

_SIZE_TOKEN = r"(?:2XS|XXXL|XXS|XXL|3XL|4XL|XL|XS|S|M|L|FREE|프리)"
_SIZE_LABEL_RE = re.compile(
    rf"(?:SIZE|사이즈|호칭|FIT)\s*[:：]?\s*"
    rf"({_SIZE_TOKEN}|\d{{2,3}})(?![A-Z0-9])",
    re.IGNORECASE,
)
_SIZE_STANDALONE_RE = re.compile(
    rf"(?m)^\s*({_SIZE_TOKEN}|\d{{2,3}})\s*$",
    re.IGNORECASE,
)
_SIZE_PAREN_RE = re.compile(
    r"(?<![A-Z0-9])(2XS|XXXL|XXS|XXL|3XL|4XL|XL|XS|S|M|L)"
    r"\s*\(\s*(?:85|90|95|100|105|110)\s*\)",
    re.IGNORECASE,
)

_CATEGORY_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("패딩", "다운", "PUFFER", "DOWN JACKET", "DOWN COAT"), "패딩/다운"),
    (("코트", "COAT", "TRENCH"), "코트"),
    (("자켓", "재킷", "JACKET", "BLAZER", "블레이저"), "자켓"),
    (("가디건", "카디건", "CARDIGAN"), "가디건"),
    (("맨투맨", "스웻셔츠", "스웨트셔츠", "SWEATSHIRT"), "맨투맨"),
    (("후드티", "후드집업", "후드", "HOODIE", "HOOD"), "후드/집업"),
    (("반팔", "긴팔", "티셔츠", "T-SHIRT", "TEE"), "티셔츠"),
    (("셔츠", "남방", "블라우스", "SHIRT", "BLOUSE"), "셔츠/남방"),
    (("원피스", "드레스", "DRESS"), "원피스"),
    (("스커트", "치마", "SKIRT"), "스커트"),
    (("데님", "청바지", "JEANS", "DENIM"), "데님/청바지"),
    (("반바지", "쇼츠", "SHORTS"), "반바지"),
    (("레깅스", "LEGGINGS"), "레깅스"),
    (("트레이닝", "조거", "JOGGER", "SWEATPANTS"), "트레이닝/조거"),
    (("팬츠", "바지", "슬랙스", "PANTS", "TROUSER"), "팬츠"),
    (("조끼", "베스트", "VEST"), "조끼/베스트"),
    (("점프수트", "OVERALL", "JUMPSUIT"), "점프수트"),
    (("가방", "백팩", "BAG", "BACKPACK"), "가방"),
    (("모자", "볼캡", "비니", "HAT", "CAP"), "모자"),
    (("스카프", "머플러", "SCARF", "MUFFLER"), "스카프"),
    (("목걸이", "반지", "팔찌", "귀걸이", "NECKLACE", "RING", "BRACELET"), "주얼리"),
    (("운동화", "스니커", "부츠", "구두", "SHOES", "SNEAKERS", "BOOTS"), "신발"),
)
_FIBER_CATEGORY_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("모헤어", "MOHAIR", "캐시미어", "CASHMERE", "메리노", "MERINO", "WOOL", "울"), "니트/스웨터"),
    (("실크", "SILK", "린넨", "LINEN", "코튼", "COTTON"), "셔츠/남방"),
)

_MATERIAL_TERMS: tuple[tuple[str, str], ...] = (
    ("KID MOHAIR", "키드 모헤어"),
    ("BABY CASHMERE", "베이비 캐시미어"),
    ("CASHMERE", "캐시미어"),
    ("MOHAIR", "모헤어"),
    ("MERINO WOOL", "메리노 울"),
    ("MERINO", "메리노 울"),
    ("LAMBSWOOL", "램스울"),
    ("ANGORA", "앙고라"),
    ("ALPACA", "알파카"),
    ("POLARTEC", "폴라텍"),
    ("GORE-TEX", "고어텍스"),
    ("POLYESTER", "폴리에스터"),
    ("ACRYLIC", "아크릴"),
    ("COTTON", "코튼"),
    ("WOOL", "울"),
    ("SILK", "실크"),
    ("LINEN", "린넨"),
    ("LEATHER", "가죽"),
    ("SUEDE", "스웨이드"),
    ("DENIM", "데님"),
    ("NYLON", "나일론"),
    ("DOWN", "다운"),
    ("키드 모헤어", "키드 모헤어"),
    ("베이비 캐시미어", "베이비 캐시미어"),
    ("캐시미어", "캐시미어"),
    ("모헤어", "모헤어"),
    ("메리노", "메리노 울"),
    ("램스울", "램스울"),
    ("앙고라", "앙고라"),
    ("알파카", "알파카"),
    ("폴리에스터", "폴리에스터"),
    ("아크릴", "아크릴"),
    ("코튼", "코튼"),
    ("울", "울"),
    ("실크", "실크"),
    ("린넨", "린넨"),
    ("가죽", "가죽"),
    ("스웨이드", "스웨이드"),
    ("데님", "데님"),
    ("나일론", "나일론"),
    ("다운", "다운"),
)
_MATERIAL_TERMS_SORTED: tuple[tuple[str, str], ...] = tuple(
    sorted(_MATERIAL_TERMS, key=lambda item: len(item[0]), reverse=True)
)

_UNISEX_AUDIENCE_RE = re.compile(r"\bUNISEX\b|남녀공용|공용", re.IGNORECASE)
_KIDS_AUDIENCE_RE = re.compile(
    r"\b(?:KIDS?|JUNIOR|TODDLER|INFANT|BOYS?|GIRLS?|YOUTH)\b|"
    r"\bBABY\b|남아|여아|유아|베이비|주니어|아동|키즈|신생아|"
    r"\b\d{1,2}\s*(?:개월|세|MONTHS?|MOS?|YEARS?|YRS?)\b|"
    r"\b(?:12M|18M|24M|[2-6]T|\d{1,2}-\d{1,2}Y)\b",
    re.IGNORECASE,
)
_WOMEN_AUDIENCE_RE = re.compile(
    r"\b(?:WOMEN|WOMENS|WOMEN'S|LADIES|LADY|FEMALE|FEMME|DONNA)\b|여성|숙녀",
    re.IGNORECASE,
)
_MEN_AUDIENCE_RE = re.compile(
    r"\b(?:MENS|MEN'S|MEN|MALE|GENTS|HOMME|UOMO)\b|남성|신사",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# OCR contracts and engine handles
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LabelOcrReading:
    """Ordered text lines and average confidence produced by one OCR pass."""

    texts: tuple[str, ...] = ()
    confidence: float = 0.0

    def __post_init__(self) -> None:
        cleaned = tuple(str(text).strip() for text in self.texts if str(text).strip())
        object.__setattr__(self, "texts", cleaned)
        if not (0.0 <= self.confidence <= 1.0):
            raise ValueError(
                f"LabelOcrReading.confidence must be in [0.0, 1.0], got {self.confidence}"
            )

    @property
    def combined_text(self) -> str:
        """Join all recognized lines with newlines for label parsing."""

        return "\n".join(self.texts)


@runtime_checkable
class LabelOcrBackend(Protocol):
    """OCR inference contract that keeps PaddleOCR out of test imports."""

    def load(self) -> None:
        """Materialize the OCR model and runtime."""
        ...

    def unload(self) -> None:
        """Release OCR model state."""
        ...

    def recognize(self, image_path: str | Path) -> LabelOcrReading:
        """Recognize all label text lines in ``image_path``."""
        ...


def _parse_paddle_result(raw: Any) -> LabelOcrReading:
    texts: list[str] = []
    confidences: list[float] = []

    def add(text: object, confidence: object) -> None:
        text_value = str(text).strip()
        if not text_value:
            return
        try:
            score = float(str(confidence))
        except (TypeError, ValueError):
            return
        texts.append(text_value)
        confidences.append(max(0.0, min(1.0, score)))

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            # PaddleOCR 3.x ``predict()`` result shape.
            rec_texts = node.get("rec_texts")
            rec_scores = node.get("rec_scores")
            if isinstance(rec_texts, list | tuple) and isinstance(rec_scores, list | tuple):
                for text, score in zip(rec_texts, rec_scores, strict=False):
                    add(text, score)
                return
            for value in node.values():
                walk(value)
            return
        if isinstance(node, list | tuple):
            if (
                len(node) == 2
                and isinstance(node[0], str)
                and isinstance(node[1], int | float)
                and not isinstance(node[1], bool)
            ):
                add(node[0], node[1])
                return
            for child in node:
                walk(child)

    walk(raw)
    average = math.fsum(confidences) / len(confidences) if confidences else 0.0
    return LabelOcrReading(texts=tuple(texts), confidence=average)


class PaddleOcrBackend:
    """Lazy PaddleOCR backend; heavy imports only happen inside :meth:`load`."""

    def __init__(self, *, language: str = "korean") -> None:
        self._language = language
        self._ocr: Any | None = None

    @staticmethod
    def is_available() -> bool:
        """Return ``True`` when the optional ``paddleocr`` package can be imported."""
        try:
            return importlib.util.find_spec("paddleocr") is not None
        except (ImportError, ValueError):
            return False

    def load(self) -> None:
        if self._ocr is not None:
            return
        try:
            paddleocr = importlib.import_module("paddleocr")
        except ImportError as exc:
            raise PaddleOcrUnavailableError(
                "PaddleOCR is not installed; install the optional 'paddleocr' dependency"
            ) from exc
        ocr_class = paddleocr.PaddleOCR
        try:
            self._ocr = ocr_class(use_angle_cls=True, lang=self._language, show_log=False)
        except (TypeError, ValueError):
            # PaddleOCR 3.x removed ``use_angle_cls`` / ``show_log``.
            self._ocr = ocr_class(lang=self._language)

    def unload(self) -> None:
        self._ocr = None
        gc.collect()

    def recognize(self, image_path: str | Path) -> LabelOcrReading:
        self.load()
        if self._ocr is None:
            raise GpuError("PaddleOCR backend failed to initialize")
        ocr_method = getattr(self._ocr, "ocr", None)
        if callable(ocr_method):
            raw = ocr_method(str(image_path), cls=True)
        else:
            raw = self._ocr.predict(str(image_path))
        return _parse_paddle_result(raw)


class PaddleLabelOcrEngine:
    """Tier-A Paddle label OCR handle managed by ``VRAMOrchestrator``."""

    def __init__(
        self,
        backend: LabelOcrBackend | None = None,
        *,
        model_id: str = DEFAULT_PADDLE_MODEL_ID,
        estimated_vram_mb: int = PADDLE_ESTIMATED_VRAM_MB,
    ) -> None:
        if not model_id.strip():
            raise ValueError("model_id must be non-empty")
        if estimated_vram_mb < 0:
            raise ValueError(
                f"estimated_vram_mb must be >= 0, got {estimated_vram_mb}"
            )
        self._backend = backend if backend is not None else PaddleOcrBackend()
        self._model_id = model_id
        self._estimated_vram_mb = int(estimated_vram_mb)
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
    def is_loaded(self) -> bool:
        return self._loaded

    def is_available(self) -> bool:
        """Return ``False`` when the optional OCR runtime is missing."""

        checker = getattr(self._backend, "is_available", None)
        if not callable(checker):
            return True
        try:
            return bool(checker())
        except (ImportError, OSError, ValueError):
            return False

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

    def read_label(self, image_path: str | Path) -> LabelOcrReading:
        """Recognize tag / care-label text and confidence for one image."""

        if not str(image_path).strip():
            raise ValueError("image_path must be non-empty")
        if not self._loaded:
            self.load()
        return self._backend.recognize(image_path)

    def extract_texts(self, image_path: str | Path) -> tuple[str, ...]:
        """Convenience wrapper returning only the recognized lines."""

        return self.read_label(image_path).texts


# ---------------------------------------------------------------------------
# Deterministic label fact extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LocalLabelFacts:
    """Brand / size / category facts parsed locally from OCR and Visual RAG."""

    brand: str = ""
    size: str = ""
    category: str = ""
    gender_target: GenderTarget = GenderTarget.MEN
    material: str = ""
    confidence: float = 0.0
    brand_source: str = "NONE"
    size_source: str = "NONE"
    category_source: str = "NONE"

    def __post_init__(self) -> None:
        if not (0.0 <= self.confidence <= 1.0):
            raise ValueError(
                f"LocalLabelFacts.confidence must be in [0.0, 1.0], got {self.confidence}"
            )

    @property
    def can_skip_paid_ai_for_band(self) -> bool:
        """True when Band's three required fields are confirmed at $0 API cost."""

        return (
            _is_confirmed_field(self.brand)
            and _is_confirmed_field(self.size)
            and _is_confirmed_field(self.category)
        )


def _compact(value: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]", "", value.casefold())


def _is_confirmed_field(value: str) -> bool:
    return value.strip().casefold() not in _UNKNOWN_FIELD_VALUES


def _normalize_texts(ocr_texts: Sequence[str] | str) -> tuple[str, ...]:
    source: Sequence[str] = (ocr_texts,) if isinstance(ocr_texts, str) else ocr_texts
    return tuple(str(text).strip() for text in source if str(text).strip())


def _alias_matches(alias: str, upper_text: str, compact_text: str) -> bool:
    alias_upper = alias.upper().strip()
    if not alias_upper:
        return False
    token_pattern = rf"(?<![0-9A-Z]){re.escape(alias_upper)}(?![0-9A-Z])"
    if re.search(token_pattern, upper_text):
        return True

    compact_alias = _compact(alias)
    if not compact_alias:
        return False
    if any(ord(char) > 127 for char in alias):
        return len(compact_alias) >= 2 and compact_alias in compact_text
    if any(not char.isalnum() for char in alias_upper):
        return len(compact_alias) >= 3 and compact_alias in compact_text
    return False


def _clean_brand_candidate(value: str) -> str:
    candidate = value.splitlines()[0].strip(" \t-:：|,;/()[]{}")
    candidate = re.split(r"\s{2,}|\|", candidate, maxsplit=1)[0].strip()
    for marker in (
        " MADE IN",
        " MADE",
        " SIZE",
        " 사이즈",
        " COLOR",
        " 색상",
        " MATERIAL",
        " 소재",
        " 제조국",
        " 제조년",
    ):
        candidate = candidate.split(marker)[0].strip()
    if candidate.casefold() in _UNKNOWN_FIELD_VALUES:
        return ""
    return candidate


def _extract_brand(texts: tuple[str, ...]) -> tuple[str, str]:
    combined = "\n".join(texts)
    label_match = _BRAND_LABEL_RE.search(combined)
    if label_match is not None:
        candidate = _clean_brand_candidate(label_match.group(1))
        if candidate:
            return canonical_brand(candidate), "OCR"

    upper_text = combined.upper()
    compact_text = _compact(upper_text)
    known_aliases = sorted(
        _KNOWN_BRAND_ALIASES,
        key=lambda alias: len(_compact(alias)),
        reverse=True,
    )
    for alias in known_aliases:
        if _alias_matches(alias, upper_text, compact_text):
            return canonical_brand(alias), "OCR"
    return "", "NONE"


def _extract_category(texts: tuple[str, ...]) -> tuple[str, str]:
    upper_text = "\n".join(texts).upper()
    for terms, category in _CATEGORY_RULES:
        if any(term.upper() in upper_text for term in terms):
            return category, "OCR"
    for terms, category in _FIBER_CATEGORY_RULES:
        if any(term.upper() in upper_text for term in terms):
            return category, "OCR"
    return "", "NONE"


def _extract_size(texts: tuple[str, ...], category: str) -> tuple[str, str]:
    combined = "\n".join(texts)
    candidates: list[str] = []
    label_match = _SIZE_LABEL_RE.search(combined)
    if label_match is not None:
        candidates.append(label_match.group(1))
    paren_match = _SIZE_PAREN_RE.search(combined)
    if paren_match is not None:
        candidates.append(paren_match.group(1))
    standalone_match = _SIZE_STANDALONE_RE.search(combined)
    if standalone_match is not None:
        candidates.append(standalone_match.group(1))

    for candidate in candidates:
        normalized = normalize_size(candidate, evidence=texts, category=category)
        if _is_confirmed_field(normalized):
            return normalized, "OCR"
    return "", "NONE"


def _extract_material(texts: tuple[str, ...]) -> str:
    upper_text = "\n".join(texts).upper()
    matched_terms: list[str] = []
    labels: list[str] = []
    for term, label in _MATERIAL_TERMS_SORTED:
        term_upper = term.upper()
        found = (
            term_upper in upper_text
            if any(ord(char) > 127 for char in term)
            else bool(
                re.search(
                    rf"(?<![0-9A-Z]){re.escape(term_upper)}(?![0-9A-Z])",
                    upper_text,
                )
            )
        )
        if not found:
            continue
        if any(term_upper in existing for existing in matched_terms):
            continue
        matched_terms.append(term_upper)
        labels.append(label)
    return ", ".join(dict.fromkeys(labels))


def _detect_explicit_audience(texts: tuple[str, ...]) -> GenderTarget | None:
    combined = _MASKED_FIBER_PHRASE_RE.sub(" ", "\n".join(texts))
    if _UNISEX_AUDIENCE_RE.search(combined):
        return GenderTarget.UNISEX
    if _KIDS_AUDIENCE_RE.search(combined):
        return GenderTarget.KIDS
    if _WOMEN_AUDIENCE_RE.search(combined):
        return GenderTarget.WOMEN
    if _MEN_AUDIENCE_RE.search(combined):
        return GenderTarget.MEN
    return None


def _high_confidence_matches(
    rag_matches: Sequence[VisualRAGMatch],
) -> list[VisualRAGMatch]:
    return sorted(
        (match for match in rag_matches if match.similarity >= HIGH_CONFIDENCE_RAG_SIMILARITY),
        key=lambda match: (-match.similarity, match.sku_id),
    )


def extract_label_facts(
    ocr_texts: Sequence[str],
    *,
    rag_matches: Sequence[VisualRAGMatch] = (),
) -> LocalLabelFacts:
    """Extract Band-ready facts from OCR text and high-confidence Visual RAG.

    OCR text is authoritative. Visual RAG history only fills missing fields when
    ``match.similarity >= 0.92``. The audience guardrail is always applied so
    ``KID MOHAIR`` / ``BABY CASHMERE`` yarn labels never misclassify adult garments
    as kids' clothing.
    """

    texts = _normalize_texts(ocr_texts)
    matches = _high_confidence_matches(rag_matches)

    brand, brand_source = _extract_brand(texts)
    category, category_source = _extract_category(texts)
    size, size_source = _extract_size(texts, category)

    for match in matches:
        if not _is_confirmed_field(brand) and match.brand.strip():
            brand = canonical_brand(match.brand)
            brand_source = "VISUAL_RAG"
        if not _is_confirmed_field(category) and _is_confirmed_field(match.category):
            category = match.category.strip()
            category_source = "VISUAL_RAG"
        if not _is_confirmed_field(size) and match.size.strip():
            candidate = normalize_size(
                match.size,
                evidence=(*texts, match.size),
                category=category or match.category,
            )
            if _is_confirmed_field(candidate):
                size = candidate
                size_source = "VISUAL_RAG"

    if not _is_confirmed_field(size) and category and is_size_exempt_category(category):
        size = "Free"
        size_source = "CATEGORY_DEFAULT"

    explicit_audience = _detect_explicit_audience(texts)
    rag_audience = next(
        (match.gender_target for match in matches if match.gender_target is not None),
        None,
    )
    from nnos.domain.gender_taxonomy import classify_brand_gender

    brand_gender = classify_brand_gender(brand, " ".join(texts))
    brand_audience = GenderTarget(brand_gender) if brand_gender is not None else None
    audience = explicit_audience or brand_audience or rag_audience or GenderTarget.UNISEX
    guarded_target, guarded_category = enforce_audience_guardrail(
        audience.value,
        category or "기타",
        brand=brand,
        size=size,
        evidence=texts,
    )
    gender_target = GenderTarget(guarded_target)
    if not _is_confirmed_field(category) and _is_confirmed_field(guarded_category):
        category = guarded_category
        category_source = "GUARDRAIL"

    material = _extract_material(texts)
    confirmed_count = sum(
        1 for value in (brand, size, category) if _is_confirmed_field(value)
    )
    confidence = (
        round(min(1.0, 0.4 + 0.2 * confirmed_count), 4)
        if texts or matches
        else 0.0
    )

    return LocalLabelFacts(
        brand=brand,
        size=size,
        category=category,
        gender_target=gender_target,
        material=material,
        confidence=confidence,
        brand_source=brand_source,
        size_source=size_source,
        category_source=category_source,
    )


__all__ = [
    "DEFAULT_PADDLE_MODEL_ID",
    "HIGH_CONFIDENCE_RAG_SIMILARITY",
    "PADDLE_ESTIMATED_VRAM_MB",
    "LabelOcrBackend",
    "LabelOcrReading",
    "LocalLabelFacts",
    "PaddleLabelOcrEngine",
    "PaddleOcrBackend",
    "PaddleOcrUnavailableError",
    "extract_label_facts",
]
