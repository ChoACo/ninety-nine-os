"""Unit tests for PR-2.2 zero-cost Band intake bypass (no OpenRouter spend)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from nnos.domain.enums import ChannelCode, GenderTarget, ShotType, SkuState
from nnos.gpu import (
    CpuFallbackBackend,
    EmbeddingRepository,
    GPUTier,
    LabelOcrReading,
    LocalGPUWorker,
    LocalLabelFacts,
    PaddleLabelOcrEngine,
    SiglipShotAndRagEngine,
    VisualRAGMatch,
    VRAMOrchestrator,
    encode_f16_vector,
    extract_label_facts,
    l2_normalize,
)
from nnos.ledger import LedgerDatabase, SkuRepository


@dataclass
class PaidAiSpy:
    """Stand-in for the paid OpenRouter intake enrichment call."""

    calls: int = 0
    cost_micro_usd: int = 0

    def enrich(self, facts: LocalLabelFacts) -> None:
        self.calls += 1
        self.cost_micro_usd += 1_000_000
        assert facts.brand or facts.category


def route_band_intake(
    facts: LocalLabelFacts,
    paid_ai: PaidAiSpy,
) -> tuple[str, int]:
    """Return ``(route, cost_micro_usd)``; confirmed facts bypass paid AI entirely."""

    if facts.can_skip_paid_ai_for_band:
        return "BAND_DIRECT", 0
    paid_ai.enrich(facts)
    return "OPENROUTER", paid_ai.cost_micro_usd


class FakeVisionBackend:
    def __init__(
        self,
        shots: Mapping[str, tuple[ShotType, float]],
        embeddings: Mapping[str, Sequence[float]],
    ) -> None:
        self._shots = dict(shots)
        self._embeddings = dict(embeddings)
        self.loaded = False

    @property
    def model_id(self) -> str:
        return "fake_siglip_so400m"

    def load(self) -> None:
        self.loaded = True

    def unload(self) -> None:
        self.loaded = False

    def classify_shot(self, image_path: str | Path) -> tuple[ShotType, float]:
        return self._shots[Path(image_path).name]

    def embed_image(self, image_path: str | Path) -> Sequence[float]:
        return self._embeddings[Path(image_path).name]


class FakeOcrBackend:
    def __init__(self, readings: Mapping[str, LabelOcrReading]) -> None:
        self._readings = dict(readings)
        self.loaded = False

    def load(self) -> None:
        self.loaded = True

    def unload(self) -> None:
        self.loaded = False

    def recognize(self, image_path: str | Path) -> LabelOcrReading:
        return self._readings[Path(image_path).name]


def _seed_sold_sku_with_embedding(
    db: LedgerDatabase,
    *,
    sku_code: str,
    content_uid: str,
    brand: str,
    category: str,
    size: str,
    final_sold_price: int,
) -> tuple[str, EmbeddingRepository]:
    sku_repo = SkuRepository(db)
    sku = sku_repo.create_sku(
        sku_code=sku_code,
        content_uid=content_uid,
        state=SkuState.SOLD,
        brand=brand,
        category=category,
        size=size,
        gender_target=GenderTarget.MEN,
        final_sold_price=final_sold_price,
        sold_channel=ChannelCode.BAND,
    )
    embedding_repo = EmbeddingRepository(db)
    embedding_repo.save_embedding(
        sku.sku_id,
        model_id="siglip_so400m",
        front_embedding_f16=encode_f16_vector(l2_normalize([1.0, 0.0, 0.0, 0.0])),
        vector_dim=4,
    )
    return sku.sku_id, embedding_repo


def test_ocr_plus_high_confidence_visual_rag_skips_paid_openrouter(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "bypass.sqlite3") as db:
        sold_sku, embedding_repo = _seed_sold_sku_with_embedding(
            db,
            sku_code="NN-BYPASS-001",
            content_uid="uid_bypass_001",
            brand="BARBOUR",
            category="자켓",
            size="L",
            final_sold_price=182_000,
        )
        query = encode_f16_vector(l2_normalize([1.0, 0.0, 0.0, 0.0]))
        rag_matches = embedding_repo.search_similar_sold(query, top_k=3)
        assert len(rag_matches) == 1
        assert rag_matches[0].sku_id == sold_sku
        assert rag_matches[0].final_sold_price_krw == 182_000

        # OCR confirms brand + size; high-confidence Visual RAG confirms category.
        facts = extract_label_facts(
            ("BRAND: BARBOUR", "SIZE: L"),
            rag_matches=rag_matches,
        )
        assert facts.brand == "BARBOUR"
        assert facts.size == "L"
        assert facts.category == "자켓"
        assert facts.category_source == "VISUAL_RAG"
        assert facts.can_skip_paid_ai_for_band is True

        paid_ai = PaidAiSpy()
        route, cost_micro_usd = route_band_intake(facts, paid_ai)

        assert route == "BAND_DIRECT"
        assert cost_micro_usd == 0
        assert paid_ai.calls == 0
        assert paid_ai.cost_micro_usd == 0


def test_insufficient_facts_delegate_to_paid_ai(tmp_path: Path) -> None:
    facts = extract_label_facts(("BRAND: NIKE",))
    assert facts.brand == "NIKE"
    assert facts.size == ""
    assert facts.category == ""
    assert facts.can_skip_paid_ai_for_band is False

    paid_ai = PaidAiSpy()
    route, cost_micro_usd = route_band_intake(facts, paid_ai)

    assert route == "OPENROUTER"
    assert cost_micro_usd == 1_000_000
    assert paid_ai.calls == 1

    low_confidence_match = VisualRAGMatch(
        sku_id="sku_sold_low",
        similarity=0.80,
        brand="NIKE",
        category="티셔츠",
        size="L",
        gender_target=GenderTarget.MEN,
    )
    low_facts = extract_label_facts(
        ("BRAND: NIKE",),
        rag_matches=(low_confidence_match,),
    )
    assert low_facts.can_skip_paid_ai_for_band is False

    low_paid_ai = PaidAiSpy()
    low_route, low_cost = route_band_intake(low_facts, low_paid_ai)
    assert low_route == "OPENROUTER"
    assert low_cost > 0
    assert low_paid_ai.calls == 1


def test_tier_a_worker_pipeline_produces_zero_cost_band_bypass(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "worker_bypass.sqlite3") as db:
        _sold_sku, embedding_repo = _seed_sold_sku_with_embedding(
            db,
            sku_code="NN-BYPASS-002",
            content_uid="uid_bypass_002",
            brand="BARBOUR",
            category="자켓",
            size="L",
            final_sold_price=175_000,
        )

        vision_backend = FakeVisionBackend(
            shots={
                "front.jpg": (ShotType.FRONT, 0.98),
                "tag.jpg": (ShotType.TAG, 0.95),
                "care.jpg": (ShotType.CARE_LABEL, 0.90),
            },
            embeddings={"front.jpg": [1.0, 0.0, 0.0, 0.0]},
        )
        engine = SiglipShotAndRagEngine(
            vision_backend,
            embedding_repository=embedding_repo,
            embedding_dim=4,
        )
        ocr_backend = FakeOcrBackend(
            {
                "tag.jpg": LabelOcrReading(
                    texts=("BRAND: BARBOUR", "SIZE: L"),
                    confidence=0.93,
                ),
                "care.jpg": LabelOcrReading(
                    texts=("CASHMERE KNIT", "MADE IN ENGLAND"),
                    confidence=0.89,
                ),
            }
        )
        ocr_engine = PaddleLabelOcrEngine(ocr_backend)
        orchestrator = VRAMOrchestrator(backend=CpuFallbackBackend())

        with LocalGPUWorker(
            orchestrator,
            idle_poll_interval_sec=None,
            perception_engine=engine,
            label_ocr_engine=ocr_engine,
        ) as worker:
            results = worker.perceive_product(
                [tmp_path / "front.jpg", tmp_path / "tag.jpg", tmp_path / "care.jpg"]
            )
            front = results[0]
            assert front.shot_type == ShotType.FRONT
            assert front.label_facts is not None
            assert front.label_facts.brand == "BARBOUR"
            assert front.label_facts.size == "L"
            assert front.label_facts.category == "니트/스웨터"
            assert front.can_skip_paid_ai_for_band is True
            assert len(front.visual_rag_matches) == 1
            assert front.visual_rag_matches[0].final_sold_price_krw == 175_000
            assert worker.current_tier == GPUTier.TIER_A_PERCEPTION

        paid_ai = PaidAiSpy()
        route, cost = route_band_intake(front.label_facts, paid_ai)
        assert route == "BAND_DIRECT"
        assert cost == 0
        assert paid_ai.calls == 0
