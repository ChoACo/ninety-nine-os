"""PR-30.4 deterministic platform copy, channel recommendations, and HUD guard."""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.domain.entities import Sku
from nnos.domain.enums import GenderTarget, SkuState
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.intelligence.band_channel_recommender import (
    BandChannelRecommender,
    ChannelRecommendationKind,
)
from nnos.intelligence.platform_copy_adapter import build_all_platform_copies
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRepository

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-4-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "pr-30-4.sqlite3")
    yield db
    db.close()


def _sku(
    *, price: int = 42_000, brand: str = "샘플브랜드", attributes: dict[str, object] | None = None
) -> Sku:
    return Sku(
        sku_id="sku-pr-30-4",
        sku_code="NN-PR304-001",
        content_uid="pr304-content-001",
        state=SkuState.ANALYZED,
        title="빈티지 데님 재킷",
        seo_title="샘플브랜드 빈티지 데님 재킷",
        brand=brand,
        size="M",
        category="아우터",
        gender_target=GenderTarget.UNISEX,
        color="인디고",
        material="면 100%",
        condition_grade="사용감 적음",
        condition_notes="소매 끝 미세한 사용감",
        description="탄탄한 데님 원단과 자연스러운 워싱이 특징입니다.",
        measurements={"shoulder": 46, "chest": 54, "length": 68},
        attributes=attributes or {},
        base_list_price_krw=price,
        band_list_price_krw=price - 5_000,
    )


def test_build_all_platform_copies_has_four_outputs_and_plain_copy_is_unbranded() -> None:
    bundles = build_all_platform_copies(_sku(), plain_description=True)

    assert set(bundles) == {"BUNJANG", "BAND", "OWN_STORE", "FRUITS"}
    assert all(bundle.title and bundle.body and bundle.price_krw > 0 for bundle in bundles.values())
    assert len(bundles["BUNJANG"].title) <= 40
    plain_body = bundles["BUNJANG"].body
    assert "실측:" in plain_body
    assert "소재:" in plain_body
    assert "상태:" in plain_body
    assert "나인티나인" not in plain_body
    assert "Ninety-Nine" not in plain_body
    assert "ninety-nine-vintage.store" not in plain_body


def test_user_edited_copy_and_price_override_are_preserved() -> None:
    sku = _sku(
        attributes={
            "user_edited_fields": ["title", "description"],
            "platform_copies": {
                "own_store": {"title": "직접 작성한 상품명", "body": "직접 작성한 본문"}
            },
        }
    )
    bundles = build_all_platform_copies(sku)

    assert bundles["OWN_STORE"].title == "직접 작성한 상품명"
    assert bundles["OWN_STORE"].body == "직접 작성한 본문"
    assert bundles["OWN_STORE"].price_krw == 42_000


def test_band_channel_recommender_uses_rotation_direct_and_brand_sales_rules() -> None:
    recommender = BandChannelRecommender()
    normal = _sku()
    low_price = _sku(price=25_000)
    verified_price = _sku(price=39_000)

    direct = recommender.recommend(
        verified_price, band_sold_brand_stats={"샘플브랜드": 2}
    )
    low_direct = recommender.recommend(low_price)
    rotate = recommender.recommend(normal, bunjang_listed_days=14, bunjang_views=30)
    stalled = recommender.recommend(normal, bunjang_listed_days=10, bunjang_views=14)
    primary = recommender.recommend(normal, band_sold_brand_stats={"샘플브랜드": 1})
    band_only = recommender.recommend(_sku(attributes={"band_only": True}))

    assert direct.kind is ChannelRecommendationKind.BAND_DIRECT
    assert "낙찰 2건" in direct.reason
    assert low_direct.kind is ChannelRecommendationKind.BAND_DIRECT
    assert rotate.kind is ChannelRecommendationKind.BAND_ROTATE
    assert "14일" in rotate.reason
    assert stalled.kind is ChannelRecommendationKind.BAND_ROTATE
    assert primary.kind is ChannelRecommendationKind.BUNJANG_PRIMARY
    assert band_only.kind is ChannelRecommendationKind.BAND_DIRECT


def test_inventory_repo_counts_only_confirmed_priced_brand_sales(
    ledger_db: LedgerDatabase,
) -> None:
    with ledger_db.write_transaction() as conn:
        for post_uid, brand, is_sold, sold_price in (
            ("sold-1", "샘플브랜드", 1, 12_000),
            ("sold-2", "샘플브랜드", 1, 15_000),
            ("not-sold", "샘플브랜드", 0, None),
            ("unpriced", "다른브랜드", 1, None),
        ):
            conn.execute(
                """
                INSERT INTO band_market_posts (
                    post_uid, band_id, account_id, is_own_post, post_url, posted_at,
                    body_text, brand, size, gender_target, category, list_price_krw,
                    comment_count, comments_summary, is_sold, sold_price_krw,
                    unsold_reason, scraped_at
                ) VALUES (?, '123', 'default', 0, ?, '2026-12-13T10:00:00+09:00',
                          '상품', ?, 'M', 'UNISEX', '자켓', 20_000,
                          0, '', ?, ?, '', '2026-12-13T10:00:00+09:00');
                """,
                (post_uid, f"https://band.us/post/{post_uid}", brand, is_sold, sold_price),
            )

    assert InventoryMatrixRepository(ledger_db).load_band_sold_brand_counts() == {
        "샘플브랜드": 2
    }


def test_sold_brand_count_repository_and_studio_badge(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    del qapp
    workspace = StudioWorkspace(ledger_db, store_profile_id="damine")
    sku = _sku(price=20_000)
    workspace._current_sku = sku
    workspace._update_channel_recommendation(sku)
    workspace._update_platform_copy_preview()

    assert workspace.channel_recommendation_badge.text() == "🟢 밴드 직행 추천"
    assert "저단가" in workspace.channel_recommendation_badge.toolTip()
    assert "Ninety-Nine" not in workspace.platform_copy_preview.toPlainText()
    assert "ninety-nine-vintage.store" not in workspace.platform_copy_preview.toPlainText()
    workspace.close()


@pytest.mark.parametrize(
    "source_path",
    tuple(sorted((_ROOT / "src/nnos/hud/views").glob("*.py"))),
    ids=lambda path: path.stem,
)
def test_hud_view_files_have_no_raw_sql(source_path: Path) -> None:
    source = source_path.read_text(encoding="utf-8")
    assert "read_connection(" not in source
    assert "write_transaction(" not in source
    assert ".execute(" not in source
