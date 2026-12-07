from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PIL import Image
from PyQt6.QtWidgets import QApplication

from nnos.domain.enums import GenderTarget
from nnos.hud.widgets.price_evidence_dialog import PriceEvidenceDialog
from nnos.intelligence.bunjang_market_pricing import (
    ListingStatus,
    MarketListing,
    _calculate_statistics,
    _parse_html_market_listings,
    _parse_json_market_listings,
    _parse_rows,
)
from nnos.intelligence.visual_reranker import VisualMarketReranker, thumbnail_vector_key
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.visual_vector_repo import VisualVectorRepository


class _ReferenceOnlyEmbedder:
    model_id = "visual-test-v1"

    def __init__(self) -> None:
        self.calls = 0
        self.unloads = 0
        self.batch_sizes: list[int] = []

    def embed_images(self, images: tuple[Image.Image, ...] | list[Image.Image]) -> np.ndarray:
        self.calls += 1
        self.batch_sizes.append(len(images))
        return np.tile(np.asarray([[1.0, 0.0]], dtype=np.float32), (len(images), 1))

    def unload(self) -> None:
        self.unloads += 1


def _vector_for_similarity(similarity: float) -> np.ndarray:
    return np.asarray(
        [similarity, float(np.sqrt(1.0 - similarity**2))],
        dtype=np.float32,
    )


def test_visual_filter_excludes_three_coats_and_market_price_tracks_seven_jackets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = LedgerDatabase(tmp_path / "visual-rerank.sqlite3")
    reference_path = tmp_path / "front.png"
    Image.new("RGB", (8, 8), (255, 0, 0)).save(reference_path)
    try:
        repository = VisualVectorRepository(db)
        listings: list[MarketListing] = []
        cached: dict[str, np.ndarray] = {}
        for index in range(10):
            is_coat = index < 3
            similarity = 0.35 if is_coat else 0.85
            thumbnail = f"https://market.example/thumb/{index}.jpg"
            cached[thumbnail_vector_key(thumbnail)] = _vector_for_similarity(similarity)
            listings.append(
                MarketListing(
                    title=("스톤아일랜드 롱패딩" if is_coat else "스톤아일랜드 셔츠자켓"),
                    price=(500_000 if is_coat else 130_000),
                    status=ListingStatus.AVAILABLE,
                    url=f"https://market.example/listing/{index}",
                    thumbnail_url=thumbnail,
                )
            )
        repository.upsert_vectors(cached, "visual-test-v1")
        embedder = _ReferenceOnlyEmbedder()
        reranker = VisualMarketReranker(repository, embedder=embedder)

        def fail_on_download(_urls: dict[str, str]) -> dict[str, Image.Image]:
            pytest.fail("A cached thumbnail must not be downloaded again")

        monkeypatch.setattr(reranker, "_download_images", fail_on_download)
        reranked, applied, matched_count, average = reranker.rerank(reference_path, listings)
        selected = [item for item in reranked if item.visual_similarity is not None]
        estimate = _calculate_statistics(
            selected,
            query="스톤아일랜드 자켓",
            source="bunjang_live",
            platforms_used=("bunjang",),
        )

        assert applied is True
        assert matched_count == 7
        assert average == pytest.approx(0.85, abs=0.002)
        assert len(reranked) == 7
        assert all("셔츠자켓" in item.title for item in reranked)
        assert all(item.visual_similarity == pytest.approx(0.85, abs=0.002) for item in reranked)
        assert estimate.sample_count == 7
        assert estimate.recommended_krw == 117_000
        assert embedder.unloads == 1
        assert embedder.batch_sizes == [1]

        second_result, _second_applied, _second_count, _second_average = reranker.rerank(
            reference_path, listings
        )
        assert len(second_result) == 7
        assert embedder.calls == 2
        assert embedder.batch_sizes == [1, 1]
    finally:
        db.close()


def test_price_evidence_dialog_shows_similarity_and_visual_summary() -> None:
    application = QApplication.instance() or QApplication(["visual-evidence-test"])
    dialog = PriceEvidenceDialog(
        {
            "visual_reranked": True,
            "visual_matched_count": 7,
            "avg_visual_similarity": 0.85,
            "ai_judge_applied": True,
            "ai_judge_candidate_count": 10,
            "ai_judge_kept_count": 7,
            "ai_judge_rejected_count": 3,
            "web_anchor_invoked": True,
            "web_anchor": {
                "retail_price_krw": 450_000,
                "used_mid_krw": 240_000,
                "sources": [{"title": "KREAM", "url": "https://kream.co.kr/products/123"}],
            },
            "comparables": [
                {
                    "platform": "bunjang",
                    "status": "available",
                    "price_krw": 130_000,
                    "title": "스톤아일랜드 셔츠자켓",
                    "visual_similarity": 0.85,
                }
            ],
        }
    )
    try:
        assert "시각 유사도 리랭킹 적용 (매칭 7건 · 평균 유사도 85%)" in (
            dialog.summary_label.text()
        )
        assert [
            dialog.comparables_table.horizontalHeaderItem(index).text()
            for index in range(dialog.comparables_table.columnCount())
        ][-1] == "유사도"
        assert dialog.comparables_table.item(0, 4).text() == "85%"
        assert "AI 매물 검수: 후보 10건 → 동급 7건 채택 (오매칭 3건 제거)" in (
            dialog.summary_label.text()
        )
        assert "웹검색 실측 앵커: 정가 450,000원 · 중고 실측 240,000원 (KREAM)" in (
            dialog.summary_label.text()
        )
    finally:
        dialog.close()
        application.processEvents()


def test_thumbnail_url_key_is_sha256_deterministic() -> None:
    assert thumbnail_vector_key("https://example.com/a.jpg") == thumbnail_vector_key(
        "https://example.com/a.jpg"
    )
    assert thumbnail_vector_key("https://example.com/a.jpg") != thumbnail_vector_key(
        "https://example.com/b.jpg"
    )


def test_marketplace_json_and_html_parsers_keep_thumbnail_urls() -> None:
    query = "Stone Island jacket"
    v8_rows = _parse_rows(
        [
            {
                "pid": "123",
                "name": query,
                "price": "120000",
                "productImage": "https://cdn.example.com/v8_w{res}.jpg",
            }
        ],
        query=query,
        brand="",
        category="",
        gender_target=GenderTarget.UNISEX,
    )
    json_rows = _parse_json_market_listings(
        {
            "products": [
                {
                    "title": query,
                    "price": 120_000,
                    "imageUrl": "https://cdn.example.com/json.jpg",
                }
            ]
        },
        query=query,
        platform="bunjang",
        brand="",
        category="",
        gender_target=GenderTarget.UNISEX,
    )
    html_rows = _parse_html_market_listings(
        '<a href="/product/123" aria-label="Stone Island jacket 120,000원">'
        '<img src="https://cdn.example.com/html.jpg" alt="Stone Island jacket">'
        "Stone Island jacket 120,000원</a>",
        base_url="https://market.example",
        query=query,
        platform="bunjang",
        brand="",
        category="",
        gender_target=GenderTarget.UNISEX,
    )

    assert [item.thumbnail_url for item in v8_rows] == [
        "https://cdn.example.com/v8_w292.jpg"
    ]
    assert [item.thumbnail_url for item in json_rows] == ["https://cdn.example.com/json.jpg"]
    assert [item.thumbnail_url for item in html_rows] == ["https://cdn.example.com/html.jpg"]


def test_bunjang_product_image_template_reaches_visual_similarity_percent(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "bunjang-template-rerank.sqlite3")
    reference_path = tmp_path / "reference.png"
    Image.new("RGB", (8, 8), (10, 20, 30)).save(reference_path)
    try:
        listings = _parse_rows(
            [
                {
                    "pid": "123",
                    "name": "시리즈 자켓",
                    "price": 120_000,
                    "productImage": "https://cdn.example.com/product_w{res}.jpg",
                }
            ],
            query="시리즈 자켓",
            brand="시리즈",
            category="자켓",
            gender_target=GenderTarget.UNISEX,
        )
        assert listings[0].thumbnail_url.endswith("product_w292.jpg")

        vectors = VisualVectorRepository(db)
        vectors.upsert_vectors(
            {thumbnail_vector_key(listings[0].thumbnail_url): np.asarray([1.0, 0.0])},
            "visual-test-v1",
        )
        reranker = VisualMarketReranker(vectors, embedder=_ReferenceOnlyEmbedder())
        reranked, applied, matched, average = reranker.rerank(reference_path, listings)

        assert applied is True
        assert matched == 1
        assert average == pytest.approx(1.0)
        assert reranked[0].visual_similarity == pytest.approx(1.0)
    finally:
        db.close()
