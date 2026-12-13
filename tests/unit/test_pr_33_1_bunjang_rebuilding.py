"""Comprehensive tests for PR-33.1 (Track 1: Bunjang Precision Rebuilding)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.registry import ChannelRegistry
from nnos.domain.bunjang_validator import (
    normalize_bunjang_tags,
    trim_bunjang_title,
    validate_bunjang_listing,
)
from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.hud.views.bunjang_studio_view import BunjangStudioView
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.bunjang_service import BunjangServiceMixin


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    existing = QApplication.instance()
    return existing if isinstance(existing, QApplication) else QApplication([])


class _DummyBunjangAdapter(BunjangAdapter):
    def __init__(
        self,
        *,
        sold_orders: tuple[dict[str, Any], ...] = (),
        live_rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self._account_id = "default"
        self._channel_code = ChannelCode.BUNJANG
        self._sold_orders = sold_orders
        self._live_rows = live_rows or []
        self.edit_calls = 0

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def channel_code(self) -> ChannelCode:
        return self._channel_code

    def fetch_sold_orders(
        self, *, days: int = 90, max_pages: int = 100
    ) -> tuple[dict[str, Any], ...]:
        del days, max_pages
        return self._sold_orders

    def sync_proshop_listings(self) -> dict[str, Any]:
        return {
            "listings": list(self._live_rows),
            "scanned_pages": 1,
            "scanned_rows": len(self._live_rows),
        }

    def update_listings_in_proshop_edit_mode(
        self, items: Any, *, page_saved_callback: Any = None
    ) -> dict[str, Any]:
        del items, page_saved_callback
        self.edit_calls += 1
        return {}


class _HarnessBunjangService(BunjangServiceMixin):
    def __init__(self, db: LedgerDatabase, adapter: _DummyBunjangAdapter, app_root: Path) -> None:
        self.db = db
        self.channel_registry = ChannelRegistry()
        self.channel_registry.register(adapter)
        self.storage = type("Storage", (), {"app_root": app_root})()

    def _managed_media_roots(self) -> tuple[Path, ...]:
        return ()

    def _media_vault_dir(self) -> Path:
        return Path(self.storage.app_root) / "vault"

    def _mark_bunjang_session_verified(self) -> None:
        return None


def test_bunjang_validator_title_trim_tags_and_damine_guard() -> None:
    long_title = "[당일발송] [XL] STONE ISLAND 스톤아일랜드 와펜 패치 오버핏 후드 자켓 점퍼"
    assert len(long_title) > 40
    trimmed = trim_bunjang_title(long_title)
    assert len(trimmed) <= 40
    assert trimmed.startswith("[당일발송] [XL]")

    tags = normalize_bunjang_tags("#빈티지, 자켓, #자켓, 오버핏, 아우터, 봄자켓, 추가태그")
    assert tags == ["빈티지", "자켓", "오버핏", "아우터", "봄자켓"]

    bad = validate_bunjang_listing(title=long_title, price_krw=950)
    assert bad.ok is False
    assert any("40자 초과" in e for e in bad.errors)
    assert any("최소 1,000원" in e for e in bad.errors)

    bad_step = validate_bunjang_listing(title="[XL] 나이키 후드", price_krw=10_050)
    assert bad_step.ok is False
    assert any("100원 단위" in e for e in bad_step.errors)

    damine_leak = validate_bunjang_listing(
        title="[XL] 나이키 후드",
        price_krw=15_000,
        plain_description=True,
        description="[ NINETY-NINE VINTAGE ] 정품",
    )
    assert damine_leak.ok is True
    assert any("다미네옷가게" in w for w in damine_leak.warnings)


def test_import_bunjang_sold_orders_updates_existing_and_imports_historical_idempotently(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    now_iso = kst_now_iso()

    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    existing_sku = sku_repo.create_sku(
        sku_code="BJ01",
        content_uid="uid-bj-existing",
        title="[당일발송] [L] 나이키 윈드러너 자켓",
        brand="나이키",
        category="자켓",
        size="L",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=32_000,
        state=SkuState.LISTED,
    )
    listing_repo.create_listing(
        sku_id=existing_sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="458800001",
        remote_url="https://m.bunjang.co.kr/products/458800001",
        listed_price_krw=32_000,
        listing_status=ListingStatus.ACTIVE,
    )

    adapter = _DummyBunjangAdapter(
        sold_orders=(
            {
                "order_id": "ord-1",
                "remote_listing_id": "458800001",
                "remote_url": "https://m.bunjang.co.kr/products/458800001",
                "title": "[당일발송] [L] 나이키 윈드러너 자켓",
                "price_krw": 30_000,
                "status": "구매확정",
                "sold_at": now_iso,
            },
            {
                "order_id": "ord-2",
                "remote_listing_id": "458800002",
                "remote_url": "https://m.bunjang.co.kr/products/458800002",
                "title": "[당일발송] [85] BEBE DE PINO 베베 드 피노 바디수트",
                "price_krw": 12_000,
                "status": "거래완료",
                "sold_at": now_iso,
            },
        )
    )
    svc = _HarnessBunjangService(db, adapter, tmp_path / "app")
    res1 = svc.import_bunjang_sold_orders(days=90)
    assert res1["scanned_orders"] == 2
    assert res1["updated_existing_sold"] == 1
    assert res1["imported_new_sold"] == 1
    assert res1["failed_count"] == 0

    refreshed = sku_repo.get_sku(existing_sku.sku_id)
    assert refreshed is not None
    assert refreshed.state == SkuState.SOLD
    assert refreshed.final_sold_price == 30_000

    hist_listing = listing_repo.find_by_remote_listing(
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="458800002",
    )
    assert hist_listing is not None
    hist_sku = sku_repo.get_sku(hist_listing.sku_id)
    assert hist_sku is not None
    assert hist_sku.state == SkuState.SOLD
    assert hist_sku.brand == "베베드피노"
    assert hist_sku.category == "원피스"
    assert SaleOutcomeRepository(db).get_for_sku(hist_sku.sku_id) is not None

    # Idempotent second run skips both already-sold orders
    res2 = svc.import_bunjang_sold_orders(days=90)
    assert res2["updated_existing_sold"] == 0
    assert res2["imported_new_sold"] == 0
    assert res2["skipped_already_sold"] == 2


def test_push_preflight_blocks_invalid_before_cdp_and_crawl_refreshes_existing_metrics(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()

    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    bad_sku = sku_repo.create_sku(
        sku_code="BJ02",
        content_uid="uid-bj-bad",
        title=(
            "[당일발송] [XL] 이 제목은 번개장터 최대 사십 글자 제한을 "
            "훨씬 넘겨버리는 테스트 상품명입니다"
        ),
        brand="나이키",
        category="자켓",
        size="XL",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=25_000,
        state=SkuState.LISTED,
    )
    listing_repo.create_listing(
        sku_id=bad_sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="458800009",
        remote_url="https://m.bunjang.co.kr/products/458800009",
        listed_price_krw=25_000,
        listing_status=ListingStatus.ACTIVE,
    )

    adapter = _DummyBunjangAdapter(
        live_rows=[
            {
                "remote_listing_id": "458800009",
                "bunjang_remote_title": bad_sku.title,
                "bunjang_remote_price_krw": 25_000,
                "bunjang_hidden": True,
                "bunjang_views": 77,
                "bunjang_likes": 5,
            }
        ]
    )
    svc = _HarnessBunjangService(db, adapter, tmp_path / "app")

    # 1. Pre-flight blocks >40-char title BEFORE launching Proshop CDP edit mode
    push_res = svc.push_bunjang_updates([bad_sku.sku_id])
    assert push_res["applied_count"] == 0
    assert push_res["failed_count"] == 1
    assert "사전 규격 검증 실패" in push_res["failed"][0]["error"]
    assert adapter.edit_calls == 0

    # 2. crawl_and_rebuild_bunjang_ledger refreshes live metrics for existing PIDs
    crawl_res = svc.crawl_and_rebuild_bunjang_ledger()
    assert crawl_res["refreshed_existing"] == 1
    updated = sku_repo.get_sku(bad_sku.sku_id)
    assert updated is not None
    assert updated.attributes["bunjang_views"] == 77
    assert updated.attributes["bunjang_likes"] == 5
    assert updated.attributes["bunjang_hidden"] is True


def test_bunjang_hub_kpis_studio_validator_and_remote_delete_sealed(
    qapp: QApplication, tmp_path: Path
) -> None:
    assert qapp is not None
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    now_iso = kst_now_iso()

    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    sku_active = sku_repo.create_sku(
        sku_code="BJ10",
        content_uid="uid-bj-10",
        title="[당일발송] [L] 스톤아일랜드 와펜 패치 오버핏 자켓 테스트 매우 긴 제목 사십자 초과",
        brand="스톤아일랜드",
        category="자켓",
        size="L",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=120_000,
        state=SkuState.LISTED,
        attributes={"bunjang_sync_dirty": True},
    )
    listing_repo.create_listing(
        sku_id=sku_active.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="458800010",
        remote_url="https://m.bunjang.co.kr/products/458800010",
        listed_price_krw=120_000,
        listing_status=ListingStatus.ACTIVE,
    )
    sku_sold = sku_repo.create_sku(
        sku_code="BJ11",
        content_uid="uid-bj-11",
        title="[L] 아디다스 트랙팬츠",
        brand="아디다스",
        category="팬츠/바지",
        size="L",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=22_000,
        state=SkuState.LISTED,
    )
    sku_sold = sku_repo.update_sku(
        sku_sold.sku_id,
        expected_lock_version=sku_sold.lock_version,
        state=SkuState.SOLD,
        sold_channel=ChannelCode.BUNJANG,
        final_sold_price=20_000,
        sold_at=now_iso,
    )
    assert sku_sold.state == SkuState.SOLD

    hub_stats = InventoryMatrixRepository(db).summarize_bunjang_hub()
    assert hub_stats["total"] == 1
    assert hub_stats["dirty"] == 1
    assert hub_stats["validation_warnings"] == 1
    assert hub_stats["sold_30d"] == 1
    assert hub_stats["sold_30d_revenue_krw"] == 20_000

    view = InventoryMatrixView(db)
    assert "판매완료 1건" in view.bunjang_hub_detail_label.text()
    assert "규격 경고" in view.bunjang_hub_detail_label.text()
    assert "1건" in view.bunjang_hub_push_dirty_button.text()
    assert view.bunjang_hub_push_dirty_button.isEnabled() is True
    view.close()

    # BunjangStudioView live validation badge & 40-char auto-trim
    draft_sku = sku_repo.create_sku(
        sku_code="BJ12",
        content_uid="uid-bj-12",
        title=(
            "[당일발송] [XL] 폴로 랄프로렌 케이블 니트 스웨터 "
            "베이지 오버핏 매우 긴 제목 사십자 초과"
        ),
        brand="폴로랄프로렌",
        category="니트/스웨터",
        size="XL",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=45_000,
        state=SkuState.ANALYZED,
    )
    studio = BunjangStudioView(db)
    assert studio.select_sku_by_id(draft_sku.sku_id) is True
    studio.title_input.setText(draft_sku.title)
    assert "규격 오류" in studio.validation_badge.text()
    assert studio.auto_trim_title_button.isEnabled() is True
    studio._auto_trim_title()
    assert len(studio.title_input.text()) <= 40
    assert "✅" in studio.validation_badge.text()
    studio.close()

    # Safety seal: hud/app.py must NEVER wire delete_bunjang_remote_and_ledger
    app_src = Path("src/nnos/hud/app.py").read_text(encoding="utf-8")
    assert "delete_bunjang_remote_and_ledger" not in app_src
