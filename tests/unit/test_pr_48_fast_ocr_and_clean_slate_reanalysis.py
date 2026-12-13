"""PR-48 tests: singleton LocalTagOcrEngine reuse & clean-slate force_refresh reanalysis."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from nnos.domain.enums import GenderTarget, MediaRole, ShotType, SkuState
from nnos.gpu.tag_ocr import TagOcrFacts
from nnos.intelligence.bunjang_market_pricing import BunjangPriceEstimate
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.analysis_service import AnalysisServiceMixin


class _CountingOcrEngine:
    init_count = 0

    def __init__(self) -> None:
        type(self).init_count += 1
        self.scan_calls = 0

    def scan(self, images: Any, *, shot_types: Any = None) -> TagOcrFacts:
        del images, shot_types
        self.scan_calls += 1
        return TagOcrFacts(raw_text="FRESH OCR POLO L")


class _FakeOpenRouter:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def call_role(self, role: str, prompt: str, **kwargs: Any) -> Any:
        del role, kwargs
        self.prompts.append(prompt)
        return SimpleNamespace(
            usage_id="usage-clean-slate",
            data={
                "title": "[L] 폴로 랄프로렌 옥스포드 셔츠",
                "brand": "폴로 랄프로렌",
                "category": "셔츠",
                "gender_target": "MEN",
                "size": "L",
                "size_source": "neck_tag",
                "color": "화이트",
                "material": "면 100%",
                "condition": "사용감 적음",
                "visual_condition_grade": "A+",
                "condition_signals": ["깨끗함"],
                "garment_season": "SPRING_FALL",
                "market_tier": "MAINSTREAM",
                "ai_suggested_price": 28000,
                "description": "깔끔한 폴로 셔츠입니다.",
            },
        )


class _DummyAnalysisService(AnalysisServiceMixin):
    def __init__(self, db: LedgerDatabase, openrouter: _FakeOpenRouter) -> None:
        self.db = db
        self.openrouter_client = openrouter
        self.gpu_worker = None
        self.local_tag_ocr_engine = None
        self.config = SimpleNamespace(
            store_profile_id="ninety_nine",
            plain_description=False,
            local_siglip_enabled=False,
        )

    def _local_siglip_enabled(self) -> bool:
        return False

    def _retail_price_provider(self) -> None:
        return None

    def _bunjang_market_estimate(self, **_kwargs: Any) -> Any:
        return BunjangPriceEstimate(query="폴로 셔츠")


def test_singleton_tag_ocr_engine_reused_across_calls(
    tmp_path: Path, monkeypatch: Any
) -> None:
    db = LedgerDatabase(tmp_path / "nnos_pr48_ocr.sqlite3")
    db.migrate()
    _CountingOcrEngine.init_count = 0
    monkeypatch.setattr(
        "nnos.services.analysis_service.LocalTagOcrEngine", _CountingOcrEngine
    )
    svc = _DummyAnalysisService(db, _FakeOpenRouter())

    first = svc._get_local_tag_ocr_engine()
    second = svc._get_local_tag_ocr_engine()
    assert first is second
    assert _CountingOcrEngine.init_count == 1


def test_force_refresh_ignores_stale_db_fields_and_manual_locks(
    tmp_path: Path, monkeypatch: Any
) -> None:
    db = LedgerDatabase(tmp_path / "nnos_pr48_clean.sqlite3")
    db.migrate()
    _CountingOcrEngine.init_count = 0
    monkeypatch.setattr(
        "nnos.services.analysis_service.LocalTagOcrEngine", _CountingOcrEngine
    )

    img_path = tmp_path / "front.jpg"
    Image.new("RGB", (64, 64), color=(240, 240, 240)).save(img_path)

    skus = SkuRepository(db)
    sku = skus.create_sku(
        sku_code="SKU-WRONG-1",
        content_uid="uid-wrong-1",
        title="[110] 잘못된브랜드 아동 패딩",
        brand="잘못된브랜드",
        category="패딩",
        gender_target=GenderTarget.KIDS,
        size="110",
        base_list_price_krw=99000,
        state=SkuState.ANALYZED,
        attributes={
            "manual_locked_fields": ["brand", "title", "gender_target", "category", "size"],
            "vintage_tier": "archive",
            "style_code": "STALE-CODE-999",
            "model_line": "STALE-LINE",
        },
    )
    skus.add_media(
        sku_id=sku.sku_id,
        media_role=MediaRole.ORIGINAL,
        shot_type=ShotType.FRONT,
        original_path=str(img_path),
        original_sha256="a" * 64,
        is_primary=True,
        local_ocr_text="STALE_WRONG_OCR_TEXT",
    )

    openrouter = _FakeOpenRouter()
    svc = _DummyAnalysisService(db, openrouter)
    updated = svc.analyze_studio_skus((sku.sku_id,), force_refresh=True)
    assert updated == (sku.sku_id,)

    # Prompt must NOT contain stale locks, stale brand, or stale DB OCR
    assert len(openrouter.prompts) == 1
    sent_prompt = openrouter.prompts[0]
    assert "사용자 확정 정보" not in sent_prompt
    assert "잘못된브랜드" not in sent_prompt
    assert "STALE_WRONG_OCR_TEXT" not in sent_prompt

    # Refreshed SKU must reflect fresh AI result, completely replacing stale DB values
    refreshed = skus.get_sku(sku.sku_id)
    assert refreshed is not None
    assert "폴로" in refreshed.brand
    assert refreshed.gender_target == GenderTarget.MEN
    assert refreshed.size == "L"
    assert refreshed.attributes.get("style_code", "") != "STALE-CODE-999"
    assert refreshed.attributes.get("vintage_tier") == "standard"
