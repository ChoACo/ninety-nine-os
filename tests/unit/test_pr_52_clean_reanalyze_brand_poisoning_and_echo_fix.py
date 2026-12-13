"""PR-52 regression tests: brand poisoning, prompt-echo, and clean-reanalyze failover."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from nnos.budget.governor import BudgetGovernor
from nnos.budget.pricing_table import NORMAL_FAILOVER_MODEL, NORMAL_ROLE_MODELS
from nnos.domain.enums import GenderTarget, MediaRole, ShotType, SkuState
from nnos.intelligence.bunjang_market_pricing import BunjangPriceEstimate
from nnos.intelligence.openrouter_client import (
    INTAKE_CATALOG_PROMPT,
    KOREAN_COPY_REQUIREMENT,
    OpenRouterClient,
    OpenRouterHttpError,
    ensure_korean_catalog_copy,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.user_correction_repo import UserCorrectionRepository, is_learnable_ai_value
from nnos.ledger.vision_cache_repo import VisionCacheRepository
from nnos.orchestrator.intake_pipeline import _catalog_title
from nnos.services.analysis_service import (
    CLEAN_REANALYZE_VISION_MODEL,
    AnalysisServiceMixin,
)


def _make_sample_product_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "brand": "STONE ISLAND",
        "model_line": "",
        "style_code": "CLG 175 251 018 287",
        "gender_target": "MEN",
        "category": "아우터 > 자켓 > 캐주얼 자켓",
        "title": "[M] STONE ISLAND 와펜 포켓 캐주얼 자켓",
        "size": "M",
        "size_source": "neck_tag",
        "color": "화이트",
        "vintage_era": "2020s",
        "material": "나일론",
        "measurements": None,
        "measurement_source": "none",
        "item_comment": (
            "전면 투포켓과 소매 와펜 디테일이 돋보이는 집업 자켓입니다. "
            "깔끔한 실루엣으로 활용도가 높습니다."
        ),
        "styling": "데님 팬츠와 스니커즈를 매치하면 깔끔하게 어울립니다.",
        "vintage_tier": "standard",
        "vintage_signals": [],
        "rarity_class": "STANDARD",
        "condition": "사용감 적음",
        "condition_notes": "전반적으로 양호한 상태입니다.",
        "visual_condition_grade": "A+",
        "condition_signals": ["양호한 원단 상태"],
        "garment_season": "SPRING_FALL",
        "market_tier": "HIGH_END",
        "features": ["와펜", "투포켓", "집업"],
        "seo_title": "[M] STONE ISLAND 와펜 포켓 자켓",
        "description": "스톤아일랜드 와펜 포켓 캐주얼 자켓 중고 상품입니다.",
        "hashtags": ["스톤아일랜드", "자켓"],
        "search_keywords": ["스톤아일랜드 자켓"],
        "clean_search_query": "스톤아일랜드 자켓",
        "ai_suggested_price": 450000,
        "design_appeal": "HIGH",
    }
    payload.update(overrides)
    return payload


def _ok_completion(model: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "gen-pr52",
        "model": model,
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": json.dumps(data, ensure_ascii=False)},
            }
        ],
        "usage": {"prompt_tokens": 500, "completion_tokens": 250},
    }


def _create_db(tmp_path: Path) -> LedgerDatabase:
    return LedgerDatabase(tmp_path / "nnos_pr52.sqlite3")


def test_user_correction_blocks_generic_brand_write_and_existing_poisoned_rows(
    tmp_path: Path,
) -> None:
    db = _create_db(tmp_path)
    repo = UserCorrectionRepository(db)

    assert not is_learnable_ai_value("brand", "노브랜드")
    assert not is_learnable_ai_value("brand", "빈티지")
    assert not is_learnable_ai_value("brand", "보세")
    assert not is_learnable_ai_value("size", "확인 필요")
    assert is_learnable_ai_value("brand", "DAKS")

    # Write-time block
    repo.record_correction(
        field_name="brand",
        ai_value="노브랜드",
        user_value="ab.f.z",
        context_brand="노브랜드",
        context_size_raw="YRS",
    )
    assert repo.find_correction(field_name="brand", ai_value="노브랜드") is None

    # Read-time block even if an older DB already contains a poisoned row
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO user_edit_corrections(
                correction_id, field_name, ai_value_norm, user_value,
                context_brand, context_size_raw, hit_count, updated_at
            ) VALUES (
                'poison1', 'brand', '노브랜드', 'ab.f.z', '노브랜드', '', 5,
                '2026-12-01T00:00:00+00:00'
            );
            """
        )
    assert (
        repo.find_correction(field_name="brand", ai_value="노브랜드", brand="노브랜드") is None
    )

    # Specific brand corrections continue working normally
    repo.record_correction(
        field_name="brand",
        ai_value="DAKS",
        user_value="닥스 / DAKS",
        context_brand="DAKS",
    )
    found = repo.find_correction(field_name="brand", ai_value="DAKS", brand="DAKS")
    assert found is not None
    assert found["user_value"] == "닥스 / DAKS"


def test_vision_cache_blocks_generic_brand_alias_write_and_existing_poisoned_rows(
    tmp_path: Path,
) -> None:
    db = _create_db(tmp_path)
    repo = VisionCacheRepository(db)

    # Write-time block
    repo.learn_brand_alias("노브랜드", "ab.f.z")
    assert repo.match_learned_brand("노브랜드") is None

    # Read-time block even if an older DB already contains a poisoned alias row
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO learned_brand_aliases(raw_text_pattern, canonical_brand, updated_at)
            VALUES ('노브랜드', 'ab.f.z', '2026-12-01T00:00:00+00:00');
            """
        )
    assert repo.match_learned_brand("노브랜드", "") is None

    # Specific brand aliases continue working normally
    repo.learn_brand_alias("DAKS", "닥스 / DAKS")
    assert repo.match_learned_brand("DAKS") == "닥스 / DAKS"


def test_prompt_echo_phrases_and_na_model_line_are_stripped() -> None:
    assert "핵심 디테일/패턴 아이템" not in KOREAN_COPY_REQUIREMENT
    assert "핵심 디테일/패턴 아이템" not in INTAKE_CATALOG_PROMPT

    sanitized = ensure_korean_catalog_copy(
        _make_sample_product_payload(
            brand="노브랜드",
            model_line="핵심 디테일 아이템",
            title="[M] 노브랜드 핵심 디테일 아이템 아우터/점퍼",
            seo_title="[M] 노브랜드 핵심 디테일/패턴 아이템 자켓",
        )
    )
    assert sanitized["model_line"] == ""
    assert "핵심 디테일" not in sanitized["title"]
    assert "핵심 디테일" not in sanitized["seo_title"]

    na_sanitized = ensure_korean_catalog_copy(_make_sample_product_payload(model_line="N/A"))
    assert na_sanitized["model_line"] == ""

    title, _seo = _catalog_title(
        {"title": "[M] 노브랜드 와펜 집업 자켓"},
        brand="STONE ISLAND",
        category="자켓",
        size="M",
        color="",
    )
    assert "노브랜드" not in title
    assert "STONE ISLAND" in title


def test_model_override_gets_thinking_token_headroom_and_steps_down_to_flash_lite_before_nano(
    tmp_path: Path,
) -> None:
    db = _create_db(tmp_path)
    governor = BudgetGovernor(db)

    class _StepDownTransport:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def post_json(self, url: str, *, headers: Any, payload: Any, timeout_sec: float) -> Any:
            self.calls.append(dict(payload))
            model = payload["model"]
            if model == CLEAN_REANALYZE_VISION_MODEL:
                # Simulate thinking model hitting output token limit or provider error
                return {
                    "id": "gen-truncated",
                    "model": model,
                    "choices": [{"finish_reason": "length", "message": {"content": "{truncated"}}],
                    "usage": {"prompt_tokens": 400, "completion_tokens": 2400},
                }
            return _ok_completion(model, _make_sample_product_payload())

    transport = _StepDownTransport()
    client = OpenRouterClient(
        api_key="test-key",
        governor=governor,
        transport=transport,
        max_attempts=3,
        rate_limit_backoff_sec=0.0,
    )

    result = client.call_role(
        "writing",
        "분석해 주세요",
        max_tokens=1_200,
        force_refresh=True,
        model_override=CLEAN_REANALYZE_VISION_MODEL,
    )

    assert len(transport.calls) == 2
    assert transport.calls[0]["model"] == CLEAN_REANALYZE_VISION_MODEL
    assert transport.calls[0]["max_tokens"] >= 2_400
    assert transport.calls[1]["model"] == NORMAL_ROLE_MODELS["writing"]
    assert result.model == NORMAL_ROLE_MODELS["writing"]
    assert result.model != NORMAL_FAILOVER_MODEL


def test_model_override_http_503_steps_down_to_flash_lite_then_nano(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    governor = BudgetGovernor(db)

    class _TwoFailTransport:
        def __init__(self) -> None:
            self.models: list[str] = []

        def post_json(self, url: str, *, headers: Any, payload: Any, timeout_sec: float) -> Any:
            model = str(payload["model"])
            self.models.append(model)
            if len(self.models) <= 2:
                raise OpenRouterHttpError(503, "Service Unavailable")
            return _ok_completion(model, _make_sample_product_payload())

    transport = _TwoFailTransport()
    client = OpenRouterClient(
        api_key="test-key",
        governor=governor,
        transport=transport,
        max_attempts=3,
        rate_limit_backoff_sec=0.0,
    )

    result = client.call_role(
        "writing",
        "분석해 주세요",
        max_tokens=1_200,
        force_refresh=True,
        model_override=CLEAN_REANALYZE_VISION_MODEL,
    )

    assert transport.models == [
        CLEAN_REANALYZE_VISION_MODEL,
        NORMAL_ROLE_MODELS["writing"],
        NORMAL_FAILOVER_MODEL,
    ]
    assert result.model == NORMAL_FAILOVER_MODEL


def test_force_refresh_skips_user_corrections_and_learned_brand_aliases(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("NNOS_DISABLE_LIVE_MARKET_PRICING", "1")
    db = _create_db(tmp_path)
    sku_repo = SkuRepository(db)
    sku = sku_repo.create_sku(
        sku_code="NN-PR52-001",
        content_uid="uid-pr52-001",
        state=SkuState.ANALYZED,
        title="[M] ab.f.z 잘못된 자켓",
        brand="ab.f.z",
        category="자켓",
        size="M",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=18_000,
    )
    img_path = tmp_path / "front.jpg"
    Image.new("RGB", (64, 64), color=(240, 240, 240)).save(img_path, format="JPEG")
    sku_repo.add_media(
        sku_id=sku.sku_id,
        original_path=str(img_path),
        original_sha256="a" * 64,
        media_role=MediaRole.ORIGINAL,
        shot_type=ShotType.FRONT,
        sort_order=0,
        is_primary=True,
    )

    # Seed specific DB correction & brand alias that would rewrite STONE ISLAND -> WRONG_BRAND
    UserCorrectionRepository(db).record_correction(
        field_name="brand",
        ai_value="STONE ISLAND",
        user_value="WRONG_BRAND",
        context_brand="STONE ISLAND",
    )
    VisionCacheRepository(db).learn_brand_alias("STONE ISLAND", "WRONG_BRAND")

    class _OkTransport:
        def post_json(self, url: str, *, headers: Any, payload: Any, timeout_sec: float) -> Any:
            return _ok_completion(str(payload["model"]), _make_sample_product_payload())

    class _StubService(AnalysisServiceMixin):
        def __init__(self, database: LedgerDatabase, or_client: OpenRouterClient) -> None:
            self.db = database
            self.openrouter_client = or_client
            self.bunjang_price_client = None
            self.retail_price_provider = None
            self.gpu_worker = None
            self.search_client = None
            self.settings_store = None

        def _local_siglip_enabled(self) -> bool:
            return False

        def _run_local_tag_ocr(self, *_args: Any, **_kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(raw_text="", summary="")

        def _bunjang_market_estimate(self, **_kwargs: Any) -> BunjangPriceEstimate:
            return BunjangPriceEstimate(query="STONE ISLAND 자켓")

    client = OpenRouterClient(
        api_key="test-key",
        governor=BudgetGovernor(db),
        transport=_OkTransport(),
        rate_limit_backoff_sec=0.0,
    )
    service = _StubService(db, client)

    service.analyze_studio_skus((sku.sku_id,), force_refresh=True)
    refreshed = sku_repo.get_sku(sku.sku_id)
    assert refreshed is not None
    assert refreshed.brand == "STONE ISLAND"
    assert "WRONG_BRAND" not in refreshed.title
