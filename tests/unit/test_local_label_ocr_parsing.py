"""Unit tests for PR-2.2 local label OCR parsing and audience guardrails."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from nnos.domain.enums import GenderTarget
from nnos.gpu import (
    GpuModelHandle,
    GPUTier,
    LabelOcrBackend,
    LabelOcrReading,
    LocalLabelFacts,
    PaddleLabelOcrEngine,
    VisualRAGMatch,
    extract_label_facts,
)


class FakeOcrBackend:
    """Deterministic ``LabelOcrBackend`` for PaddleOCR handle tests."""

    def __init__(self, readings: Mapping[str, LabelOcrReading]) -> None:
        self._readings = dict(readings)
        self.loaded = False
        self.load_count = 0
        self.unload_count = 0

    def load(self) -> None:
        self.loaded = True
        self.load_count += 1

    def unload(self) -> None:
        self.loaded = False
        self.unload_count += 1

    def recognize(self, image_path: str | Path) -> LabelOcrReading:
        return self._readings[Path(image_path).name]


def test_extracts_brand_size_category_and_material_from_tag_and_care_labels() -> None:
    facts = extract_label_facts(
        (
            "BRAND: TOMMY HILFIGER",
            "SIZE: M",
            "COTTON SHIRT",
            "MADE IN VIETNAM",
        )
    )

    assert facts.brand == "타미 힐피거 / TOMMY HILFIGER"
    assert facts.size == "M"
    assert facts.category == "셔츠/남방"
    assert facts.material == "코튼"
    assert facts.gender_target == GenderTarget.UNISEX
    assert facts.can_skip_paid_ai_for_band is True
    assert facts.confidence == pytest.approx(1.0)
    assert facts.brand_source == "OCR"
    assert facts.size_source == "OCR"
    assert facts.category_source == "OCR"


def test_manufacturer_name_on_care_label_is_not_taken_as_garment_brand() -> None:
    facts = extract_label_facts(
        (
            "제조사: LG패션",
            "MANUFACTURER: SAMSUNG C&T",
            "BRAND: POLO RALPH LAUREN",
            "SIZE: M",
        )
    )

    assert facts.brand == "POLO RALPH LAUREN"


def test_kid_mohair_and_baby_cashmere_are_materials_not_kids_audience() -> None:
    kid_mohair = extract_label_facts(
        (
            "BRAND: WOOYOUNGMI",
            "KID MOHAIR",
            "CASHMERE",
            "SIZE: L",
        )
    )
    assert kid_mohair.gender_target == GenderTarget.MEN
    assert kid_mohair.gender_target != GenderTarget.KIDS
    assert kid_mohair.category == "니트/스웨터"
    assert "키드 모헤어" in kid_mohair.material
    assert "캐시미어" in kid_mohair.material
    assert kid_mohair.can_skip_paid_ai_for_band is True

    baby_cashmere = extract_label_facts(
        (
            "BABY CASHMERE",
            "SIZE: XL",
            "BRAND: ACNE STUDIOS",
        )
    )
    assert baby_cashmere.gender_target == GenderTarget.UNISEX
    assert baby_cashmere.gender_target != GenderTarget.KIDS
    assert baby_cashmere.category == "니트/스웨터"
    assert baby_cashmere.can_skip_paid_ai_for_band is True


def test_explicit_kids_audience_is_preserved_by_guardrail() -> None:
    facts = extract_label_facts(
        (
            "KIDS",
            "BRAND: NIKE",
            "SIZE: 120",
            "COTTON HOODIE",
        )
    )

    assert facts.gender_target == GenderTarget.KIDS
    assert facts.brand == "NIKE"
    assert facts.size == "120"
    assert facts.category == "후드/집업"
    assert facts.can_skip_paid_ai_for_band is True


def test_high_confidence_visual_rag_fills_missing_fields_at_092_threshold() -> None:
    high_confidence = VisualRAGMatch(
        sku_id="sku_sold_001",
        similarity=0.94,
        brand="BARBOUR",
        category="자켓",
        size="M",
        gender_target=GenderTarget.WOMEN,
        final_sold_price_krw=180_000,
    )
    facts = extract_label_facts(("BRAND: BARBOUR",), rag_matches=(high_confidence,))

    assert facts.brand == "BARBOUR"
    assert facts.size == "M"
    assert facts.category == "자켓"
    assert facts.gender_target == GenderTarget.WOMEN
    assert facts.size_source == "VISUAL_RAG"
    assert facts.category_source == "VISUAL_RAG"
    assert facts.can_skip_paid_ai_for_band is True

    exactly_at_threshold = VisualRAGMatch(
        sku_id="sku_sold_002",
        similarity=0.92,
        brand="BARBOUR",
        category="자켓",
        size="L",
        gender_target=GenderTarget.MEN,
    )
    threshold_facts = extract_label_facts((), rag_matches=(exactly_at_threshold,))
    assert threshold_facts.can_skip_paid_ai_for_band is True

    low_confidence = VisualRAGMatch(
        sku_id="sku_sold_003",
        similarity=0.919_999,
        brand="BARBOUR",
        category="자켓",
        size="L",
        gender_target=GenderTarget.MEN,
    )
    low_facts = extract_label_facts(("BRAND: BARBOUR",), rag_matches=(low_confidence,))
    assert low_facts.size == ""
    assert low_facts.category == ""
    assert low_facts.can_skip_paid_ai_for_band is False


def test_ocr_fields_take_priority_over_visual_rag_defaults() -> None:
    match = VisualRAGMatch(
        sku_id="sku_sold_010",
        similarity=0.99,
        brand="MONCLER",
        category="패딩/다운",
        size="XL",
        gender_target=GenderTarget.MEN,
    )
    facts = extract_label_facts(
        ("BRAND: BARBOUR", "SIZE: S", "NYLON JACKET"),
        rag_matches=(match,),
    )

    assert facts.brand == "BARBOUR"
    assert facts.size == "S"
    assert facts.category == "자켓"
    assert facts.can_skip_paid_ai_for_band is True


def test_paddle_label_ocr_engine_exposes_gpu_handle_contract() -> None:
    reading = LabelOcrReading(
        texts=("BRAND: HAZZYS", "SIZE: 95"),
        confidence=0.91,
    )
    backend = FakeOcrBackend({"tag.jpg": reading})
    engine = PaddleLabelOcrEngine(backend)

    assert isinstance(backend, LabelOcrBackend)
    assert isinstance(engine, GpuModelHandle)
    assert engine.tier == GPUTier.TIER_A_PERCEPTION
    assert engine.estimated_vram_mb == 700
    assert engine.model_id == "paddleocr_ppocr_v5"
    assert engine.is_loaded is False

    result = engine.read_label("C:/photos/tag.jpg")
    assert result == reading
    assert engine.is_loaded is True
    assert backend.load_count == 1
    assert engine.extract_texts("C:/photos/tag.jpg") == ("BRAND: HAZZYS", "SIZE: 95")

    engine.unload()
    assert engine.is_loaded is False
    assert backend.unload_count == 1

    with pytest.raises(ValueError):
        engine.read_label("")


def test_band_bypass_rejects_placeholder_values_but_accepts_free_size() -> None:
    placeholder = LocalLabelFacts(
        brand="기타",
        size="확인 필요",
        category="",
    )
    assert placeholder.can_skip_paid_ai_for_band is False

    accessory = LocalLabelFacts(
        brand="HERMES",
        size="Free",
        category="가방",
    )
    assert accessory.can_skip_paid_ai_for_band is True
