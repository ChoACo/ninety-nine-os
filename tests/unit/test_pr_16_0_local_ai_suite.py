from __future__ import annotations

from pathlib import Path

import numpy as np

from nnos.gpu import model_loading, semantic_reranker
from nnos.gpu.semantic_reranker import LocalSemanticReranker, deterministic_relevance
from nnos.gpu.tag_ocr import parse_tag_ocr
from nnos.gpu.text_embedder import LocalDenseTextEmbedder
from nnos.intelligence.bunjang_market_pricing import (
    BunjangMarketPriceClient,
    BunjangPriceEstimate,
    ListingStatus,
    MarketListing,
    _calculate_statistics,
)
from nnos.intelligence.deterministic_query import extract_model_line
from nnos.intelligence.pricing_engine_v2 import _market_samples_are_sufficient, calculate_price_v2
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.market_warehouse_repo import MarketWarehouseRepository


def test_tag_ocr_parser_extracts_identity_fields() -> None:
    facts = parse_tag_ocr("日本製\nMEXICO 66 NM\n1183C522-200\n270mm\n울 80% 캐시미어 20%")
    assert facts.style_code == "1183C522-200"
    assert facts.origin == "日本製"
    assert {"울", "캐시미어"}.issubset(set(facts.ocr_materials))
    assert "270mm" in facts.ocr_sizes


def test_model_line_is_extracted_from_catalog_title() -> None:
    assert (
        extract_model_line(
            "Onitsuka Tiger 오니츠카타이거 멕시코66 스니커즈 270mm",
            brand="Onitsuka Tiger",
            category="스니커즈",
        )
        == "멕시코66"
    )


class _FourPlatformClient(BunjangMarketPriceClient):
    def _fetch_bunjang(self, query: str, **kwargs: object) -> list[MarketListing]:
        return [
            MarketListing(
                f"Bunjang series; jacket {index}",
                100_000 + index * 10_000,
                status=ListingStatus.AVAILABLE,
                query=query,
            )
            for index in range(5)
        ]

    def _fetch_html_platform(
        self, platform: str, query: str, **kwargs: object
    ) -> list[MarketListing]:
        return [
            MarketListing(
                f"{platform} premium series jacket",
                240_000,
                status=ListingStatus.AVAILABLE,
                platform=platform,
                query=query,
            )
        ]

    def fetch_similar_products(self, bunjang_pid: str, **kwargs: object) -> list[MarketListing]:
        return [
            MarketListing(
                "Bunjang similar series jacket",
                180_000,
                status=ListingStatus.AVAILABLE,
                is_similar_product=True,
            )
        ]


def test_deep_collection_queries_all_platforms_after_five_bunjang_results() -> None:
    result = _FourPlatformClient().estimate(brand="Series", category="자켓", bunjang_pid="12345")
    platforms = set(result.platforms_used)
    assert {"bunjang", "fruitsfamily", "joongna", "karrot"}.issubset(platforms)
    assert any("premium" in str(item["title"]) for item in result.sample_listings)


def test_semantic_fallback_rejects_competing_sneaker_models() -> None:
    query = "Onitsuka Tiger | 오니츠카타이거 | 멕시코66 | 스니커즈"
    for model in ("파브레", "세라노", "슬립온"):
        assert deterministic_relevance(query, f"오니츠카타이거 {model} 운동화") < 0.42


class _FixedSemanticScores:
    def score(self, query: str, documents: list[str]) -> list[float]:
        del query
        return [
            0.10 if any(token in doc for token in ("파브레", "세라노", "슬립온")) else 0.90
            for doc in documents
        ]


class _ModelCandidateClient(BunjangMarketPriceClient):
    def _fetch_bunjang(self, query: str, **kwargs: object) -> list[MarketListing]:
        titles = [
            "오니츠카타이거 멕시코66 정품 1",
            "오니츠카타이거 멕시코66 정품 2",
            "오니츠카타이거 멕시코66 정품 3",
            "오니츠카이거 파브레 운동화",
            "오니츠카타이거 세라노 스니커즈",
        ]
        return [
            MarketListing(title, 100_000 + index * 10_000, query=query)
            for index, title in enumerate(titles)
        ]

    def _fetch_html_platform(
        self, platform: str, query: str, **kwargs: object
    ) -> list[MarketListing]:
        return []


def test_semantic_cutoff_removes_other_model_candidates() -> None:
    result = _ModelCandidateClient(semantic_reranker=_FixedSemanticScores()).estimate(
        brand="오니츠카타이거", category="스니커즈", model_line="멕시코66"
    )
    titles = [str(item["title"]) for item in result.sample_listings]
    assert len(titles) == 3
    assert not any(token in title for title in titles for token in ("파브레", "세라노", "슬립온"))
    assert result.semantic_reranked
    assert result.semantic_matched_count == 3


def test_cross_modal_weights_prioritize_true_model_comparables() -> None:
    listings = [
        MarketListing("series; jacket", 35_000, semantic_score=0.20),
        MarketListing("series; jacket exact A", 144_400, semantic_score=0.91),
        MarketListing("series; jacket exact B", 150_000, semantic_score=0.86),
        MarketListing("series; jacket exact C", 100_000, semantic_score=0.82),
    ]
    estimate = _calculate_statistics(
        listings, query="series;", source="bunjang_live", platforms_used=("bunjang",)
    )
    assert estimate.p50_krw >= 100_000
    assert estimate.avg_semantic_similarity is not None


def test_three_listing_dead_zone_no_longer_rejects_domestic_estimate() -> None:
    estimate = BunjangPriceEstimate(
        recommended_krw=130_000,
        median_krw=144_400,
        p25_krw=100_000,
        p50_krw=144_400,
        p75_krw=150_000,
        sample_count=3,
        sold_count=0,
        source="bunjang_live",
    )
    assert _market_samples_are_sufficient(estimate)
    price = calculate_price_v2(
        estimate=estimate,
        brand="Series",
        size="M",
        gender_target="MEN",
        visual_condition_grade="A",
        market_tier="MAINSTREAM",
        garment_season="ALL_SEASON",
    )
    assert 100_000 <= price.recommended_krw <= 150_000
    assert price.recommended_krw != 35_000


def test_warehouse_semantic_vector_migration_and_lookup(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "semantic.sqlite3")
    try:
        repo = MarketWarehouseRepository(db)
        repo.upsert_listings(
            [
                {
                    "platform": "bunjang",
                    "remote_key": "series-1",
                    "title": "코오롱 시리즈 재킷",
                    "price": 120_000,
                }
            ],
            brand_key="코오롱",
            category_key="자켓",
            now="2026-12-01T09:00:00+09:00",
        )
        embedder = LocalDenseTextEmbedder()
        indexed = embedder.embed(["코오롱 시리즈 재킷"])
        assert repo.upsert_text_vectors({"bunjang:series-1": indexed[0]}, embedder.model_id) == 1
        found = repo.search_semantic_listings(
            "series;",
            embedder=embedder,
            model_id=embedder.model_id,
            brand_key="코오롱",
            category_key="자켓",
            threshold=0.72,
        )
        assert found and found[0]["title"] == "코오롱 시리즈 재킷"
        query = embedder.embed(["MEXICO 66 NM"])[0]
        translated = embedder.embed(["멕시코66 니폰메이드"])[0]
        assert float(np.dot(query, translated)) >= 0.72
        with db.read_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='warehouse_text_vectors'"
                ).fetchone()
                is not None
            )
    finally:
        db.close()


def test_external_gpu_busy_yields_to_deterministic_fallback(monkeypatch: object) -> None:
    monkeypatch.setattr(semantic_reranker, "read_system_gpu_metrics", lambda: object())
    monkeypatch.setattr(semantic_reranker, "current_process_gpu_allocated_mb", lambda: 0)
    monkeypatch.setattr(semantic_reranker, "is_external_gpu_busy", lambda *args, **kwargs: True)
    reranker = LocalSemanticReranker()
    monkeypatch.setattr(reranker, "_load", lambda: (_ for _ in ()).throw(AssertionError("loaded")))
    unloaded: list[bool] = []
    monkeypatch.setattr(reranker, "unload", lambda: unloaded.append(True))
    assert reranker.score("멕시코66", ["오니츠카타이거 파브레"])[0] < 0.42
    assert unloaded == [True]


def test_model_download_policy_allows_runtime_and_blocks_offline(monkeypatch: object) -> None:
    monkeypatch.setattr(model_loading, "is_test_environment", lambda: False)
    monkeypatch.delenv("NNOS_OFFLINE_MODELS", raising=False)
    assert model_loading.model_downloads_allowed()
    monkeypatch.setenv("NNOS_OFFLINE_MODELS", "1")
    assert not model_loading.model_downloads_allowed()


def test_pytest_environment_forces_local_only_model_loading(
    monkeypatch: object, tmp_path: Path
) -> None:
    models_root = tmp_path / "models"
    monkeypatch.setenv("NNOS_MODEL_CACHE_ROOT", str(models_root))
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "offline-policy::test-loader")
    options = model_loading.prepare_model_loading()
    assert options == {"local_files_only": True}
    assert not models_root.exists()
