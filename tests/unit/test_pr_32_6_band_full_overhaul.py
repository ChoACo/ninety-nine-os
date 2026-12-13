"""Comprehensive tests for PR-32.6 (Phase 1+2+3 All-in-One Naver Band Overhaul)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from PyQt6.QtWidgets import QApplication

from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.domain.metadata_repair import infer_sku_metadata, is_bogus_brand
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.hud.widgets.band_product_dialog import BandProductDialog
from nnos.intelligence.channel_cross_linker import ChannelCrossLinker
from nnos.ledger.band_ledger_repo import (
    BandLedgerPost,
    BandLedgerRepository,
    format_short_band_pid,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.cashflow_models import summarize_band_sales_by_date
from nnos.services.cross_channel_reconcile_service import (
    BunjangSoldBandAction,
    CrossChannelReconcileService,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    existing = QApplication.instance()
    return existing if isinstance(existing, QApplication) else QApplication([])


def _make_img(path: Path, color: tuple[int, int, int]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 64), color).save(path)
    return str(path)


def test_phase1_metadata_repair_fixes_bodysuit_age_sizes_and_brands() -> None:
    # 1. 바디수트 must never be classified as 정장/수트
    r1 = infer_sku_metadata(
        title="[85] BEBE DE PINO 베베 드 피노 꽃무늬 바디수트",
        current_category="정장/수트",
        price_krw=5000,
    )
    assert r1.brand == "베베드피노"
    assert r1.category == "원피스"
    assert r1.gender_target == GenderTarget.KIDS
    assert r1.size == "85"

    # 2. Age size [11-12세] must never become a brand
    assert is_bogus_brand("11-12세") is True
    assert is_bogus_brand("14/16") is True
    assert is_bogus_brand("61-90") is True
    r2 = infer_sku_metadata(
        title="[11-12세] Roa&Jane 체크 플리츠 스커트",
        current_brand="11-12세",
        price_krw=5000,
    )
    assert r2.brand == "로아앤제인"
    assert r2.size == "11-12세"
    assert r2.gender_target == GenderTarget.KIDS
    assert r2.category == "스커트"

    # 3. Compound size [14/16] + expanded brands
    r3 = infer_sku_metadata(title="[14/16] Columbia 아동 14/16 콜롬비아 팬츠")
    assert r3.brand == "컬럼비아"
    assert r3.size == "14/16"

    for title, expected_brand in (
        ("[100] CHASECULT 체스컬트 그래픽 후드티", "체스컬트"),
        ("[F] STUDIO TOMBOY 스튜디오 톰보이 원피스", "스튜디오톰보이"),
        ("[XL] Under Armour 언더아머 로고 후드", "언더아머"),
        ("[155] KANGOL 아동 캥거루 로고 맨투맨", "캉골"),
        ("[XL] Calvin Klein 캘빈클라인 로고 팬츠", "캘빈클라인"),
        ("[100] LOUIS CASTEL 루이카스텔 패딩", "루이카스텔"),
        ("[XL] UNITED COLORS OF BENETTON 니트", "베네통"),
        ("[38] agnes b. 아가네스베 체크 패턴 슬랙스", "아그네스베"),
        ("[S] Thursday Island 써스데이 아일랜드 원피스", "써스데이아일랜드"),
        ("[M] S-BIN JEANS 와이드 데님 팬츠", "S-BIN"),
    ):
        repaired = infer_sku_metadata(title=title)
        assert repaired.brand == expected_brand, f"Failed for {title}: got {repaired.brand}"


def test_phase1_daily_settlement_no_duplicate_size_prefix_and_short_pid() -> None:
    assert format_short_band_pid("72376285_10461234") == "10461234"
    assert format_short_band_pid("band_abcd1234") == "band_abcd1234"

    summary = summarize_band_sales_by_date(
        [
            {
                "posted_at": "2026-12-12T10:00:00+09:00",
                "status_label": "판매확정",
                "is_sold": True,
                "sold_price_krw": 5000,
                "title": "[85] BEBE DE PINO 베베 드 피노 꽃무늬 바디수트",
                "size": "85",
            },
            {
                "posted_at": "2026-12-12T11:00:00+09:00",
                "status_label": "판매확정",
                "is_sold": True,
                "sold_price_krw": 5000,
                "title": "[61-90] SJ 허리 밴딩 슬랙스",
                "size": "90",
            },
            {
                "posted_at": "2026-12-12T12:00:00+09:00",
                "status_label": "판매확정",
                "is_sold": True,
                "sold_price_krw": 10000,
                "title": "UMBRO 맨투맨",
                "size": "100",
            },
        ]
    )
    items_text = summary["dates"][0]["items_summary"]
    assert "[85] [85]" not in items_text
    assert "[90] [61-90]" not in items_text
    assert "[85] BEBE DE PINO" in items_text
    assert "[100] UMBRO 맨투맨 (10,000원)" in items_text


def test_phase1_and_2_band_table_columns_dialog_and_photo_backup(
    qapp: QApplication, tmp_path: Path
) -> None:
    assert qapp is not None
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    now_iso = kst_now_iso()

    band_img = _make_img(tmp_path / "band_post.jpg", (40, 120, 200))
    sku_img = _make_img(tmp_path / "sku_front.jpg", (200, 80, 40))

    # Create one OS SKU + Bunjang listing
    sku_repo = SkuRepository(db)
    sku = sku_repo.create_sku(
        sku_code="6001",
        content_uid="uid-adidas-jacket",
        title="[당일발송] [XL] 아디다스 트랙 자켓",
        brand="아디다스",
        category="자켓",
        size="XL",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=25_000,
        state=SkuState.LISTED,
    )
    ListingRepository(db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="458899999",
        remote_url="https://m.bunjang.co.kr/products/458899999",
        listed_price_krw=25_000,
        listing_status=ListingStatus.ACTIVE,
    )
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO sku_media (
                media_id, sku_id, original_path, original_sha256, is_primary, sort_order, created_at
            ) VALUES ('med_1', ?, ?, 'deadbeef', 1, 0, ?);
            """,
            (sku.sku_id, sku_img, now_iso),
        )

    # Create one standalone unlinked Band post with stale bad metadata
    band_repo = BandLedgerRepository(db)
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="72376285_10469901",
                post_uid="uid_9901",
                post_url="https://band.us/band/72376285/post/10469901",
                band_id="72376285",
                account_id="default",
                title="[85] BEBE DE PINO 베베 드 피노 꽃무늬 바디수트",
                body_text="[85] BEBE DE PINO 베베 드 피노 꽃무늬 바디수트\n5,000원",
                brand="",
                category="정장/수트",
                gender_target="UNISEX",
                size="85",
                list_price_krw=5000,
                post_status="ACTIVE",
                comment_count=0,
                thumbnail_path=band_img,
                posted_at=now_iso,
            )
        ]
    )

    # Batch repair fixes stale 정장/수트 & brand
    repaired_count = band_repo.repair_all_metadata(days=90)
    assert repaired_count == 1
    post = band_repo.get_post("72376285_10469901")
    assert post is not None
    assert post.brand == "베베드피노"
    assert post.category == "원피스"

    # Local photo backup creates band_backup/YYYYMMDD/<band_pid>/
    backed = band_repo.backup_post_photos(tmp_path / "app_root", post, download_remote=False)
    assert len(backed) == 1
    assert "band_backup" in backed[0]
    assert Path(backed[0]).is_file()

    # Check 13-column Band table rendering: col 1 has Band photo, col 2 has short ID,
    # col 10 ("연결 OS 상품") has NO icon and "—" when unlinked
    view = InventoryMatrixView(db)
    assert view.band_sold_table.columnCount() == 13
    assert view.band_sold_table.rowCount() == 1
    assert not view.band_sold_table.item(0, 1).icon().isNull()
    assert view.band_sold_table.item(0, 2).text() == "10469901"
    assert view.band_sold_table.item(0, 10).text() == "—"
    assert view.band_sold_table.item(0, 10).icon().isNull()
    assert "현재 필터 1건 표시" in view.band_filter_count_label.text()

    # Phase 2: BandProductDialog manual 1:1 link, unlink, metadata edit & sale confirm
    dialog = BandProductDialog(db, "72376285_10469901")
    dialog._refresh_sku_picker("아디다스")
    assert dialog.sku_picker_combo.count() == 1
    dialog._apply_manual_link()
    linked_post = band_repo.get_post("72376285_10469901")
    assert linked_post is not None
    assert linked_post.linked_sku_id == sku.sku_id
    assert linked_post.link_status == "MANUAL"
    assert linked_post.linked_bunjang_pid == "458899999"

    # Refresh table and verify col 10 now shows linked SKU icon + Bunjang PID
    view._refresh_band_sold_table()
    assert "458899999" in view.band_sold_table.item(0, 10).text()
    assert not view.band_sold_table.item(0, 10).icon().isNull()

    # Unlink marks UNLINKED permanently
    dialog._apply_unlink()
    unlinked_post = band_repo.get_post("72376285_10469901")
    assert unlinked_post is not None
    assert unlinked_post.linked_sku_id == ""

    dialog.close()
    view.close()


def test_phase3_visual_similarity_2nd_pass_and_bidirectional_safety(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    now_iso = kst_now_iso()

    sku_repo = SkuRepository(db)
    band_repo = BandLedgerRepository(db)

    # SKU A: Adidas Jacket (different wording from Band post, but identical visual embedding)
    sku_a = sku_repo.create_sku(
        sku_code="6002",
        content_uid="uid-adidas-vis",
        title="[당일발송] [L] 아디다스 빈티지 트랙 점퍼",
        brand="아디다스",
        category="자켓",
        size="L",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=30_000,
        state=SkuState.LISTED,
    )
    # SKU B: Nike Pants (contradictory category & brand — must be blocked even with same vector)
    sku_b = sku_repo.create_sku(
        sku_code="6003",
        content_uid="uid-nike-pants-vis",
        title="[당일발송] [L] 나이키 조거 팬츠",
        brand="나이키",
        category="팬츠/바지",
        size="L",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=20_000,
        state=SkuState.LISTED,
    )

    vec = np.array([0.6, 0.8, 0.0, 0.0], dtype=np.float32)
    vec_f16 = vec.astype(np.float16).tobytes()
    vec_f32 = vec.tobytes()

    with db.write_transaction() as conn:
        for sid in (sku_a.sku_id, sku_b.sku_id):
            conn.execute(
                """
                INSERT INTO sku_embeddings (
                    sku_id, model_id, vector_dim, front_embedding_f16, created_at
                )
                VALUES (?, 'siglip-test', 4, ?, ?);
                """,
                (sid, vec_f16, now_iso),
            )
        conn.execute(
            """
            INSERT INTO band_market_posts (
                post_uid, band_id, post_url, body_text, is_own_post,
                visual_embedding, embedding_dim, posted_at, scraped_at
            ) VALUES (
                'uid_vis_1', '72376285', 'https://band.us/band/72376285/post/200001',
                '[L] 삼선 집업 바람막이', 1, ?, 4, ?, ?
            );
            """,
            (vec_f32, now_iso, now_iso),
        )

    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="72376285_200001",
                post_uid="uid_vis_1",
                post_url="https://band.us/band/72376285/post/200001",
                band_id="72376285",
                account_id="default",
                title="[L] 삼선 집업 바람막이",
                brand="",
                category="자켓",
                gender_target="MEN",
                size="L",
                list_price_krw=10_000,
                post_status="ACTIVE",
                comment_count=2,
                posted_at=now_iso,
            )
        ]
    )

    result = ChannelCrossLinker(db).reconcile_band_to_skus(days=30)
    assert result["linked_1to1"] == 1
    assert result["visual_linked"] == 1
    linked = band_repo.get_post("72376285_200001")
    assert linked is not None
    assert linked.linked_sku_id == sku_a.sku_id
    assert "사진 시각 유사도" in linked.link_rationale

    # Respect UNLINKED: after user unlinks, re-running cross-linker must NOT re-link
    band_repo.unlink_cross_link("72376285_200001")
    result2 = ChannelCrossLinker(db).reconcile_band_to_skus(days=30)
    assert result2["linked_1to1"] == 0
    still_unlinked = band_repo.get_post("72376285_200001")
    assert still_unlinked is not None and still_unlinked.linked_sku_id == ""

    # Bidirectional safety: Bunjang SOLD + Band post has 2 comments in band_ledger_posts
    # -> DOUBLE_SALE_WARNING (never auto-deleted)
    sku_repo.update_sku(
        sku_a.sku_id,
        expected_lock_version=sku_a.lock_version,
        state=SkuState.SOLD,
        sold_channel=ChannelCode.BUNJANG,
        final_sold_price=30_000,
        sold_at=now_iso,
    )
    delete_called: list[str] = []
    reconcile = CrossChannelReconcileService(db).reconcile_bunjang_sold_against_band(
        [sku_a.sku_id],
        delete_band_post=lambda url: (delete_called.append(url) or True),
    )
    assert delete_called == []
    assert len(reconcile.items) == 1
    assert reconcile.items[0].action == BunjangSoldBandAction.FLAGGED_DOUBLE_SALE_WARNING


@pytest.mark.parametrize(
    "view_file",
    [
        "src/nnos/hud/views/inventory_matrix_band_tab.py",
        "src/nnos/hud/widgets/band_product_dialog.py",
    ],
)
def test_zero_raw_sql_in_band_hud_files(view_file: str) -> None:
    content = Path(view_file).read_text(encoding="utf-8")
    assert "SELECT " not in content
    assert "UPDATE " not in content
    assert "INSERT INTO" not in content
    assert "DELETE FROM" not in content
