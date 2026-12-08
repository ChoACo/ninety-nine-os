from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import nnos.services.analysis_service as analysis_service_module
from nnos.bootstrap import NnosRuntime
from nnos.domain.enums import GenderTarget, ShotType, SkuState
from nnos.domain.normalization import (
    enforce_audience_guardrail,
    normalize_gbt_adult_size,
)
from nnos.gpu.tag_ocr import parse_tag_ocr
from nnos.intelligence.bunjang_market_pricing import BunjangPriceEstimate
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.ledger.user_correction_repo import UserCorrectionRepository


def _make_sku(db: LedgerDatabase, tmp_path: Path, name: str) -> str:
    image_path = tmp_path / f"{name}.jpg"
    Image.new("RGB", (64, 48), (90, 110, 130)).save(image_path, format="JPEG")
    uow = LedgerUnitOfWork(db)
    sku = uow.register_sku(
        sku_code=f"NN-PR19-{name}",
        content_uid=f"pr19-content-{name}",
        title=f"상품 {name}",
        brand="원래 브랜드",
        size="M",
        category="기타",
        base_list_price_krw=30_000,
    )
    SkuRepository(db).add_media(
        sku_id=sku.sku_id,
        original_path=str(image_path),
        original_sha256=hashlib.sha256(image_path.read_bytes()).hexdigest(),
        shot_type=ShotType.FRONT,
        sort_order=0,
        is_primary=True,
    )
    uow.transition_sku_state(
        sku.sku_id,
        SkuState.PHOTOGRAPHED,
        event_type="SKU_PHOTOGRAPHED",
        actor="pr_19_0_test",
    )
    return sku.sku_id


def _runtime(db: LedgerDatabase, openrouter: object, market: object) -> NnosRuntime:
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = db
    runtime.unit_of_work = LedgerUnitOfWork(db)
    runtime.use_local_siglip = False
    runtime.openrouter_client = openrouter
    runtime.bunjang_price_client = market
    runtime.retail_price_provider = None
    runtime.local_tag_ocr_engine = SimpleNamespace(
        scan=lambda *_args, **_kwargs: parse_tag_ocr("")
    )
    return runtime


def _ai_response(**changes: object) -> dict[str, object]:
    response: dict[str, object] = {
        "brand": "AI 추측 브랜드",
        "category": "코트",
        "size": "M",
        "size_source": "neck_tag",
        "gender_target": "MEN",
        "title": "AI 코트",
        "seo_title": "AI 코트",
        "condition": "사용감 적음",
        "condition_notes": "양호",
        "visual_condition_grade": "A",
        "condition_signals": [],
        "garment_season": "ALL_SEASON",
        "market_tier": "MAINSTREAM",
        "color": "검정",
        "material": "면",
        "measurements": None,
        "measurement_source": "none",
        "model_line": "AI 모델",
        "style_code": "AI-CODE",
        "item_comment": "깔끔한 실루엣의 코트입니다. 단정한 디자인입니다.",
        "styling": "셔츠와 함께 연출하기 좋습니다.",
        "description": "상태 좋은 코트입니다.",
        "hashtags": [],
        "search_keywords": ["AI 추측 브랜드 코트"],
        "ai_suggested_price": 45_000,
    }
    response.update(changes)
    return response


class _OpenRouter:
    def __init__(self, data: dict[str, object]) -> None:
        self.data = data
        self.prompts: list[str] = []
        self.calls = 0

    def call_role(self, _role: str, prompt: str, **_kwargs: object) -> SimpleNamespace:
        self.calls += 1
        self.prompts.append(prompt)
        return SimpleNamespace(data=dict(self.data), usage_id=f"pr19-{self.calls}")


class _MarketProvider:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def estimate(self, **kwargs: object) -> BunjangPriceEstimate:
        self.calls.append(kwargs)
        return BunjangPriceEstimate()


@pytest.fixture
def ledger_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr-19-0.sqlite3")
    yield db
    db.close()


@pytest.mark.parametrize(
    ("printed", "gender", "expected"),
    [
        ("160/84A", "WOMEN", "S(55)"),
        ("165/88A", "WOMEN", "M(66)"),
        ("170/92A", "WOMEN", "L(77)"),
        ("155/80A", "UNISEX", "XS(44)"),
        ("165/88A", "MEN", "S(90)"),
    ],
)
def test_gbt_adult_sizes_map_without_kids_false_positive(
    printed: str, gender: str, expected: str
) -> None:
    assert normalize_gbt_adult_size(printed, gender) == expected
    assert enforce_audience_guardrail("KIDS", "상의", size=printed) == (
        "UNISEX",
        "상의",
    )


@pytest.mark.parametrize("printed", ["KIDS 160호", "10-12Y"])
def test_explicit_kids_size_notation_stays_kids(printed: str) -> None:
    assert enforce_audience_guardrail("KIDS", "키즈 상의", size=printed)[0] == "KIDS"
    assert normalize_gbt_adult_size(printed, "WOMEN") is None


def test_gbt_care_tag_evidence_overrides_ai_kids_prediction(
    ledger_db: LedgerDatabase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        analysis_service_module,
        "lookup_web_market_anchor_if_needed",
        lambda *_args, **_kwargs: (None, False),
    )
    openrouter = _OpenRouter(
        _ai_response(size="160/84A", size_source="care_tag", gender_target="KIDS")
    )
    runtime = _runtime(ledger_db, openrouter, _MarketProvider())
    runtime.local_tag_ocr_engine = SimpleNamespace(
        scan=lambda *_args, **_kwargs: parse_tag_ocr("GB/T 160/84A")
    )
    sku_id = _make_sku(ledger_db, tmp_path, "GBT-END-TO-END")

    assert runtime.analyze_sku(sku_id) == (sku_id,)
    analyzed = SkuRepository(ledger_db).get_sku(sku_id)
    assert analyzed is not None
    assert analyzed.gender_target == GenderTarget.UNISEX
    assert analyzed.size == "S(55)"


def test_force_refresh_keeps_all_manually_confirmed_fields_and_reprices(
    ledger_db: LedgerDatabase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        analysis_service_module,
        "lookup_web_market_anchor_if_needed",
        lambda *_args, **_kwargs: (None, False),
    )
    sku_id = _make_sku(ledger_db, tmp_path, "MANUAL-LOCK")
    repository = SkuRepository(ledger_db)
    sku = repository.get_sku(sku_id)
    assert sku is not None
    runtime = _runtime(
        ledger_db,
        _OpenRouter(_ai_response()),
        market := _MarketProvider(),
    )
    corrected = runtime.save_studio_sku(
        sku_id,
        sku.lock_version,
        {
            "title": "[55] KENZO MEXICO 66 NM 코트",
            "brand": "KENZO",
            "category": "코트",
            "gender_target": GenderTarget.WOMEN,
            "size": "55",
            "base_list_price_krw": 88_000,
            "band_list_price_krw": 88_000,
            "condition_grade": "사용감 없음",
            "color": "네이비",
            "material": "울",
            "attributes": {
                **sku.attributes,
                "model_line": "MEXICO 66 NM",
                "style_code": "1183C522-200",
            },
        },
    )
    assert set(corrected.attributes["manual_locked_fields"]) >= {
        "title",
        "brand",
        "category",
        "gender_target",
        "size",
        "base_list_price_krw",
        "condition",
        "color",
        "material",
        "model_line",
        "style_code",
    }

    assert runtime.analyze_sku(sku_id, force_refresh=True) == (sku_id,)
    analyzed = repository.get_sku(sku_id)
    assert analyzed is not None
    assert analyzed.title == "[55] KENZO MEXICO 66 NM 코트"
    assert analyzed.brand == "KENZO"
    assert analyzed.gender_target == GenderTarget.WOMEN
    assert analyzed.size == "55"
    assert analyzed.category == "코트"
    assert analyzed.base_list_price_krw == 88_000
    assert analyzed.condition_grade == "사용감 없음"
    assert analyzed.color == "네이비"
    assert analyzed.material == "울"
    assert analyzed.attributes["model_line"] == "MEXICO 66 NM"
    assert analyzed.attributes["style_code"] == "1183C522-200"
    assert analyzed.attributes["ai_recommended_price_krw"] is not None
    assert "사용자 확정 정보 - 절대 변경·무시 금지" in runtime.openrouter_client.prompts[0]
    assert "KENZO" in runtime.openrouter_client.prompts[0]
    assert market.calls[0]["brand"] == "KENZO"
    assert market.calls[0]["gender_target"] == "WOMEN"
    assert market.calls[0]["size"] == "55"
    assert market.calls[0]["model_line"] == "MEXICO 66 NM"
    assert market.calls[0]["style_code"] == "1183C522-200"


def test_user_correction_learning_applies_to_a_later_sku(
    ledger_db: LedgerDatabase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        analysis_service_module,
        "lookup_web_market_anchor_if_needed",
        lambda *_args, **_kwargs: (None, False),
    )
    data = _ai_response(
        brand="오인식 브랜드",
        size="160",
        size_source="care_tag",
        gender_target="KIDS",
        category="주니어 코트",
    )
    openrouter = _OpenRouter(data)
    market = _MarketProvider()
    runtime = _runtime(ledger_db, openrouter, market)
    runtime.local_tag_ocr_engine = SimpleNamespace(
        scan=lambda *_args, **_kwargs: parse_tag_ocr("GB/T 160/84A")
    )

    first_id = _make_sku(ledger_db, tmp_path, "LEARNING-ONE")
    assert runtime.analyze_sku(first_id) == (first_id,)
    first = SkuRepository(ledger_db).get_sku(first_id)
    assert first is not None
    corrected = runtime.save_studio_sku(
        first_id,
        first.lock_version,
        {
            "brand": "KENZO",
            "size": "S(55)",
            "gender_target": GenderTarget.WOMEN,
            "category": "코트",
        },
    )
    assert set(corrected.attributes["manual_locked_fields"]) >= {
        "brand", "size", "gender_target", "category"
    }

    learned = UserCorrectionRepository(ledger_db)
    with ledger_db.read_connection() as conn:
        correction_count = conn.execute(
            "SELECT COUNT(*) FROM user_edit_corrections WHERE hit_count >= 1;"
        ).fetchone()[0]
    assert correction_count >= 4

    second_id = _make_sku(ledger_db, tmp_path, "LEARNING-TWO")
    assert runtime.analyze_sku(second_id) == (second_id,)
    second = SkuRepository(ledger_db).get_sku(second_id)
    assert second is not None
    assert second.brand == "KENZO"
    assert second.size == "S(55)"
    assert second.gender_target == GenderTarget.WOMEN
    assert second.category == "코트"
    applied = second.attributes["applied_user_corrections"]
    assert {item["field_name"] for item in applied} >= {
        "brand", "size", "gender_target", "category"
    }
    assert learned.find_correction(
        field_name="brand",
        ai_value="오인식 브랜드",
        brand="오인식 브랜드",
        size_raw="160",
        evidence="GB/T 160/84A",
    ) is not None


def test_duplicate_user_corrections_increment_hit_count(ledger_db: LedgerDatabase) -> None:
    repository = UserCorrectionRepository(ledger_db)
    for _ in range(2):
        repository.record_correction(
            field_name="brand",
            ai_value="AI Brand",
            user_value="Correct Brand",
            context_brand="AI Brand",
            context_size_raw="M",
        )

    correction = repository.find_correction(
        field_name="brand",
        ai_value="AI Brand",
        brand="AI Brand",
        size_raw="M",
    )
    assert correction is not None
    assert correction["hit_count"] == 2
