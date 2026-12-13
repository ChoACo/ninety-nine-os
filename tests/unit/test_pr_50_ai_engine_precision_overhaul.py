"""PR-50: AI analysis engine precision overhaul regression tests."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from nnos.budget.governor import BudgetGovernor
from nnos.domain.enums import BudgetBucket, GenderTarget, MediaRole, ShotType, SkuState
from nnos.domain.normalization import (
    enforce_size_measurement_evidence,
    normalize_size,
)
from nnos.gpu import tag_ocr as tag_ocr_module
from nnos.gpu.tag_ocr import LocalTagOcrEngine
from nnos.intelligence.bunjang_market_pricing import BunjangPriceEstimate
from nnos.intelligence.openrouter_client import (
    HttpTransport,
    OpenRouterClient,
    _untyped_vision_indices,
    select_vision_image_indices,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.analysis_service import (
    CLEAN_REANALYZE_VISION_MODEL,
    STUDIO_VISION_MAX_IMAGE_COUNT,
    AnalysisServiceMixin,
)


def test_untyped_vision_indices_never_drops_neck_tag_index_3() -> None:
    """6-photo set [front, back, detail, neck_tag, care1, care2] must keep index 3."""
    indices_5 = _untyped_vision_indices(6, 5)
    assert len(indices_5) == 5
    assert len(set(indices_5)) == 5
    assert 0 in indices_5
    assert 3 in indices_5
    assert 4 in indices_5
    assert 5 in indices_5

    indices_6 = select_vision_image_indices([None] * 6, limit=STUDIO_VISION_MAX_IMAGE_COUNT)
    assert indices_6 == (0, 1, 2, 3, 4, 5)

    indices_7 = _untyped_vision_indices(7, 6)
    assert len(indices_7) == 6
    assert len(set(indices_7)) == 6
    assert 0 in indices_7
    assert {4, 5, 6}.issubset(set(indices_7))


@pytest.mark.parametrize("bad_token", ["YRS", "YR", "yrs", "CM", "MM", "SIZE", "KIDS", "N/A"])
def test_bare_unit_and_placeholder_sizes_are_rejected(bad_token: str) -> None:
    guarded = enforce_size_measurement_evidence(
        {"size": bad_token, "size_source": "neck_tag", "measurement_source": "none"}
    )
    assert guarded["size"] == "확인 필요"
    assert guarded["size_source"] == "none"
    assert normalize_size(bad_token, category="여성의류 > 원피스") == "확인 필요"


@pytest.mark.parametrize("valid_size", ["F1", "10-12YRS", "13-15Y", "55", "XL"])
def test_real_sizes_survive_size_evidence_guard(valid_size: str) -> None:
    guarded = enforce_size_measurement_evidence(
        {"size": valid_size, "size_source": "neck_tag", "measurement_source": "none"}
    )
    assert guarded["size"] == valid_size
    assert guarded["size_source"] == "neck_tag"


def test_local_tag_ocr_engine_caches_rapidocr_backend_across_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = 0

    class _FakeRapidBackend:
        def __init__(self) -> None:
            nonlocal created
            created += 1

        def recognize(self, _image: Any) -> tuple[list[tuple[Any, str, float]], Any]:
            return ([([], "ab.f.z F1", 0.99)], None)

    monkeypatch.setattr(tag_ocr_module, "_RapidOcrBackend", _FakeRapidBackend)
    monkeypatch.setattr(tag_ocr_module, "model_downloads_allowed", lambda: True)

    img_path = tmp_path / "neck_tag.jpg"
    Image.new("RGB", (64, 64), color=(240, 220, 225)).save(img_path)

    engine = LocalTagOcrEngine()
    first = engine.scan([img_path])
    second = engine.scan([img_path])

    assert created == 1
    assert "ab.f.z" in first.raw_text
    assert "ab.f.z" in second.raw_text


class _CapturingTransport(HttpTransport):
    def __init__(self) -> None:
        self.models: list[str] = []

    def post_json(
        self,
        url: str,
        *,
        headers: Any,
        payload: Any,
        timeout_sec: float,
    ) -> dict[str, Any]:
        del url, headers, timeout_sec
        model = str(payload["model"])
        self.models.append(model)
        return {
            "model": model,
            "choices": [
                {
                    "message": {
                        "content": '{"ok": true}'
                    }
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }


def test_openrouter_call_role_honors_model_override(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    governor = BudgetGovernor(db)
    transport = _CapturingTransport()
    client = OpenRouterClient(
        governor=governor,
        api_key="test-key",
        transport=transport,
        sleep_fn=lambda _: None,
    )

    result = client.call_role(
        "writing",
        "테스트 프롬프트",
        bucket=BudgetBucket.OPS,
        force_refresh=True,
        model_override=CLEAN_REANALYZE_VISION_MODEL,
        response_schema={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": True,
        },
    )

    assert transport.models == [CLEAN_REANALYZE_VISION_MODEL]
    assert result.model == CLEAN_REANALYZE_VISION_MODEL


class _CaptureClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def call_role(self, role: str, prompt: str, **kwargs: Any) -> Any:
        self.calls.append({"role": role, "prompt": prompt, **kwargs})
        return SimpleNamespace(
            model=kwargs.get("model_override") or "google/gemini-2.5-flash-lite",
            data={
                "title": "[F1] ab.f.z 배색 롱 원피스",
                "brand": "ab.f.z",
                "model_line": "배색 롱",
                "category": "여성의류 > 원피스",
                "size": "F1",
                "size_source": "neck_tag",
                "measurement_source": "none",
                "color": "핑크",
                "material": "폴리에스터 66%, 면 30%, 폴리우레탄 4%",
                "gender_target": "WOMEN",
                "condition_notes": "사용감 적음",
                "item_comment": "깔끔한 컬러 배색이 돋보이는 롱 원피스입니다.",
                "description": "깔끔한 컬러 배색이 돋보이는 롱 원피스입니다.",
                "visual_condition_grade": "A",
                "condition_signals": ["전반적 양호"],
                "garment_season": "ALL_SEASON",
                "market_tier": "NON_MAINSTREAM",
            },
            from_cache=False,
            usage_id="usage-pr50-1",
        )


class _StubAnalysisService(AnalysisServiceMixin):
    def __init__(self, db: LedgerDatabase, client: _CaptureClient) -> None:
        self.db = db
        self.openrouter_client = client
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
        return BunjangPriceEstimate(query="ab.f.z 원피스")


def test_clean_reanalyze_sends_6_photos_uses_flash_and_zero_echo_prompt(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    repo = SkuRepository(db)
    sku = repo.create_sku(
        sku_code="SKU-PR50-001",
        content_uid="uid-pr50-001",
        state=SkuState.ANALYZED,
        title="[YRS] 노브랜드 YRS 체크 패턴 롱 원피스",
        brand="노브랜드",
        category="아동의류 > 원피스/드레스",
        gender_target=GenderTarget.KIDS,
        size="YRS",
    )
    for idx in range(6):
        img = tmp_path / f"photo_{idx}.jpg"
        Image.new("RGB", (80, 80), color=(200, 180 + idx * 5, 190)).save(img)
        repo.add_media(
            sku_id=sku.sku_id,
            media_role=MediaRole.ORIGINAL,
            original_path=str(img),
            original_sha256=f"{idx:064x}",
            shot_type=ShotType.UNKNOWN,
            sort_order=idx,
            is_primary=(idx == 0),
        )

    client = _CaptureClient()
    service = _StubAnalysisService(db, client)
    service.analyze_studio_skus((sku.sku_id,), force_refresh=True)

    assert len(client.calls) == 1
    call = client.calls[0]
    assert len(call["images"]) == 6
    assert call["max_images"] == STUDIO_VISION_MAX_IMAGE_COUNT
    assert call["model_override"] == CLEAN_REANALYZE_VISION_MODEL
    assert call["force_refresh"] is True
    assert "체크 패턴" not in call["prompt"]
    assert "YRS" not in call["prompt"]
