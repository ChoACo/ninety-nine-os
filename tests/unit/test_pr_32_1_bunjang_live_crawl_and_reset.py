"""PR-32.1: Bunjang live ledger rebuild, backup creation, and clean selective reset."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from PyQt6.QtWidgets import QApplication

from nnos.bootstrap import NnosRuntime
from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.bunjang.proshop_common import BUNJANG_MANAGE_URL
from nnos.channels.bunjang.proshop_sync import ProshopSyncMixin
from nnos.channels.registry import ChannelRegistry
from nnos.config.paths import StorageConfig
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.hud.views.settings_view import SettingsView
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-32-1-tests"])


def test_parse_bunjang_detail_payload_expands_pms_v3_images_and_metadata() -> None:
    payload = {
        "data": {
            "product": {
                "name": "[BOSS] [당일발송] [36] BOSS 스트라이프 셔츠",
                "price": 25000,
                "description": "실측 가슴 52 총장 74 상태 좋습니다.",
                "category": {"id": "320050100"},
                "brand": {"name": "BOSS"},
                "keywords": ["보스", "셔츠"],
                "imageUrl": "https://media.bunjang.co.kr/product/123456_{cnt}_170000_w{res}.jpg",
                "imageCount": 3,
            }
        }
    }
    parsed = ProshopSyncMixin._parse_bunjang_detail_payload("123456", payload)

    assert parsed["pid"] == "123456"
    assert parsed["description"] == "실측 가슴 52 총장 74 상태 좋습니다."
    assert parsed["category_id"] == "320050100"
    assert parsed["brand_name"] == "BOSS"
    assert parsed["keywords"] == ("보스", "셔츠")
    assert parsed["image_urls"] == (
        "https://media.bunjang.co.kr/product/123456_1_170000_w856.jpg",
        "https://media.bunjang.co.kr/product/123456_2_170000_w856.jpg",
        "https://media.bunjang.co.kr/product/123456_3_170000_w856.jpg",
    )


def test_crawl_and_rebuild_bunjang_ledger_creates_backup_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "data")
    storage.ensure_directories()
    db = LedgerDatabase(storage.ledger_db_path)

    class _FakeBunjangAdapter(BunjangAdapter):
        def __init__(self) -> None:
            self._account_id = "default"
            self._channel_code = ChannelCode.BUNJANG

        @property
        def channel_code(self) -> ChannelCode:
            return self._channel_code

        def sync_proshop_listings(self) -> dict[str, Any]:
            return {
                "scanned_pages": 1,
                "scanned_rows": 2,
                "listings": [
                    {
                        "remote_listing_id": "380001",
                        "bunjang_remote_title": "[BOSS] [당일발송] [36] BOSS 셔츠",
                        "bunjang_remote_price_krw": 25000,
                        "bunjang_hidden": False,
                        "bunjang_views": 42,
                        "bunjang_likes": 5,
                        "bunjang_registered_at": "2026-11-01T10:00:00+09:00",
                    },
                    {
                        "remote_listing_id": "380002",
                        "bunjang_remote_title": "[105] 파렌하이트 심플 자켓 블랙",
                        "bunjang_remote_price_krw": 76500,
                        "bunjang_hidden": True,
                        "bunjang_views": 11,
                        "bunjang_likes": 0,
                        "bunjang_registered_at": "2026-11-05T10:00:00+09:00",
                    },
                ],
            }

        def fetch_proshop_product_details(
            self, pids: Any, *, progress_callback: Any = None
        ) -> dict[str, dict[str, Any]]:
            _ = progress_callback
            return {
                pid: {
                    "pid": pid,
                    "title": "",
                    "price_krw": None,
                    "description": f"상세 설명 {pid}",
                    "category_id": "320050100",
                    "brand_name": "BOSS" if pid == "380001" else "",
                    "keywords": ("빈티지",),
                    "image_urls": (f"https://example.invalid/{pid}_1.jpg",),
                }
                for pid in pids
            }

    registry = ChannelRegistry()
    registry.register(_FakeBunjangAdapter())

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.storage = storage
    runtime.db = db
    runtime.channel_registry = registry

    def _fake_download(_url: str, dest: Path) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (16, 16), color="navy").save(dest, format="JPEG")
        return True

    monkeypatch.setattr(NnosRuntime, "_download_bunjang_image", staticmethod(_fake_download))

    backup_root = tmp_path / "bunjang_backup"
    result = runtime.crawl_and_rebuild_bunjang_ledger(backup_root=backup_root)

    assert result["imported_count"] == 2
    assert result["visible_count"] == 1
    assert result["hidden_count"] == 1
    assert result["skipped_existing"] == 0
    assert result["failed_count"] == 0
    assert result["total_photos"] == 2
    assert result["empty_photo_count"] == 0

    # Verify backup folders & metadata.json
    meta_files = sorted(backup_root.rglob("metadata.json"))
    assert len(meta_files) == 2
    meta_by_pid = {
        json.loads(path.read_text(encoding="utf-8"))["pid"]: json.loads(
            path.read_text(encoding="utf-8")
        )
        for path in meta_files
    }
    assert meta_by_pid["380001"]["description"] == "상세 설명 380001"
    assert meta_by_pid["380002"]["bunjang_hidden"] is True

    # Verify DB rows (exact visibility + synced timestamp + parsed brand/size)
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    sku_visible = skus.get_by_sku_code("380001")
    sku_hidden = skus.get_by_sku_code("380002")
    assert sku_visible is not None and sku_hidden is not None
    assert sku_visible.brand == "BOSS"
    assert sku_visible.size == "36"
    assert sku_hidden.size == "105"

    lst_visible = listings.list_for_sku(sku_visible.sku_id)[0]
    lst_hidden = listings.list_for_sku(sku_hidden.sku_id)[0]
    assert lst_visible.listing_status == ListingStatus.ACTIVE
    assert lst_visible.last_synced_at is not None
    assert lst_hidden.listing_status == ListingStatus.DELISTED
    assert lst_hidden.last_synced_at is not None

    # Idempotent second run skips already-imported PIDs
    second = runtime.crawl_and_rebuild_bunjang_ledger(backup_root=backup_root)
    assert second["imported_count"] == 0
    assert second["skipped_existing"] == 2
    db.close()


@pytest.mark.parametrize(
    ("api_payload", "expects_fallback"),
    [
        (None, True),
        (
            {
                "data": {
                    "product": {
                        "name": "API 상품",
                        "description": "",
                        "imageUrls": [],
                    }
                }
            },
            True,
        ),
        (
            {
                "data": {
                    "product": {
                        "name": "API 상품",
                        "description": "API 설명",
                        "imageUrls": [],
                    }
                }
            },
            True,
        ),
        (
            {
                "data": {
                    "product": {
                        "name": "API 상품",
                        "description": "",
                        "imageUrls": ["https://media.bunjang.co.kr/api-only.jpg"],
                    }
                }
            },
            True,
        ),
        (
            {
                "data": {
                    "product": {
                        "name": "API 상품",
                        "description": "API 설명",
                        "imageUrls": ["https://media.bunjang.co.kr/api-only.jpg"],
                    }
                }
            },
            False,
        ),
    ],
)
def test_fetch_proshop_product_details_uses_mobile_dom_fallback(
    api_payload: object,
    expects_fallback: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_urls = [
        "https://media.bunjang.co.kr/product/380099_2_170000_w640.jpg?width=640",
        "https://media.bunjang.co.kr/product/380099_1_170000_w640.jpg",
        "https://media.bunjang.co.kr/product/380099_1_170000_w1280.jpg",
        "https://media.bunjang.co.kr/product/380099_2_170000.jpg",
        "https://media.bunjang.co.kr/product/999999_1_170000_w2048.jpg",
    ]

    class _FakePage:
        url = "https://m.bunjang.co.kr/products/380099"

        def __init__(self) -> None:
            self.gotos: list[tuple[str, str | None]] = []
            self.waits: list[int] = []

        def goto(
            self, url: str, *, wait_until: str, timeout: int | None = None
        ) -> None:
            _ = timeout
            self.gotos.append((url, wait_until))

        def evaluate(self, expression: str, arg: object = None) -> object:
            if "const urls = [" in expression:
                return api_payload
            if "document.images" in expression:
                return image_urls
            if "document.querySelectorAll" in expression:
                return {
                    "description": "상세 설명\n배송비 3,000원\n이 상품과 비슷해요",
                    "bodyText": "",
                }
            if "window.scrollTo" in expression:
                return None
            raise AssertionError(f"Unexpected evaluate expression: {expression[:80]}")

        def wait_for_timeout(self, milliseconds: int) -> None:
            self.waits.append(milliseconds)

    class _FakeTransport:
        def acquire_session(self, _name: str) -> Any:
            from contextlib import nullcontext

            return nullcontext()

        def ensure_single_tab(self) -> None:
            return None

        def acquire_primary_page(self) -> _FakePage:
            return page

    page = _FakePage()
    adapter = BunjangAdapter(transport=_FakeTransport())  # type: ignore[arg-type]
    monkeypatch.setattr(adapter, "_acquire_page", lambda: page)

    details = adapter.fetch_proshop_product_details(["380099"])

    assert page.gotos[0] == (BUNJANG_MANAGE_URL, "domcontentloaded")
    detail = details["380099"]
    if expects_fallback:
        assert page.gotos[1] == (
            "https://m.bunjang.co.kr/products/380099",
            "domcontentloaded",
        )
        assert detail["image_urls"] == (
            "https://media.bunjang.co.kr/product/380099_1_170000_w1280.jpg",
            "https://media.bunjang.co.kr/product/380099_2_170000.jpg",
        )
        assert detail["image_url_candidates"] == (
            (
                "https://media.bunjang.co.kr/product/380099_1_170000_w1280.jpg",
                "https://media.bunjang.co.kr/product/380099_1_170000_w640.jpg",
            ),
            (
                "https://media.bunjang.co.kr/product/380099_2_170000.jpg",
                "https://media.bunjang.co.kr/product/380099_2_170000_w640.jpg?width=640",
            ),
        )
        assert 600 in page.waits
    else:
        assert len(page.gotos) == 1
        assert detail["image_urls"] == ("https://media.bunjang.co.kr/api-only.jpg",)
        assert page.waits == [100]
    expected_description = "상세 설명"
    if isinstance(api_payload, dict):
        api_product = api_payload.get("data", {}).get("product", {})
        if api_product.get("description"):
            expected_description = api_product["description"]
    assert detail["description"] == expected_description


def test_download_bunjang_image_strips_resize_query_and_saves_jpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.request

    from nnos.bootstrap import NnosRuntime

    source = io.BytesIO()
    Image.new("RGBA", (20, 12), color=(255, 0, 0, 100)).save(source, format="PNG")
    payload = source.getvalue()
    requested: list[str] = []

    def _fake_urlopen(request: Any, timeout: int) -> io.BytesIO:
        _ = timeout
        requested.append(request.full_url)
        if len(requested) == 1:
            raise OSError("original candidate unavailable")
        return io.BytesIO(payload)

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    dest = tmp_path / "01.jpg"
    url = (
        "https://media.bunjang.co.kr/product/380099_1_170000_w640.jpg"
        "?width=320&quality=70&token=keep"
    )

    assert NnosRuntime._download_bunjang_image(url, dest)
    assert requested == [
        "https://media.bunjang.co.kr/product/380099_1_170000_w640.jpg?token=keep",
        url,
    ]
    with Image.open(dest) as saved:
        assert saved.format == "JPEG"
        assert saved.mode == "RGB"
        assert saved.size == (20, 12)
        red, green, blue = saved.getpixel((0, 0))
        assert red > green > 0 and red > blue > 0
    assert not dest.with_suffix(".jpg.part").exists()


def test_download_bunjang_image_applies_exif_orientation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.request

    from nnos.bootstrap import NnosRuntime

    source = io.BytesIO()
    image = Image.new("RGB", (20, 12), color="navy")
    exif = image.getexif()
    exif[274] = 6
    image.save(source, format="JPEG", exif=exif)
    payload = source.getvalue()
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda _request, timeout: io.BytesIO(payload),
    )
    dest = tmp_path / "02.jpg"

    assert NnosRuntime._download_bunjang_image(
        "https://media.bunjang.co.kr/product/380099_2_170000.jpg", dest
    )
    with Image.open(dest) as saved:
        assert saved.size == (12, 20)
        assert saved.getexif().get(274, 1) == 1


def test_reset_inventory_ledger_creates_backup_and_preserves_market_intelligence(
    tmp_path: Path,
) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "data")
    storage.ensure_directories()
    db = LedgerDatabase(storage.ledger_db_path)

    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO api_usage_log (
                usage_id, week_key_kst, bucket, role, requested_model,
                budget_mode, settlement_status, actual_micro_usd, created_at
            ) VALUES (
                'u-keep', '2026-W50', 'ops', 'writing', 'test/model',
                'NORMAL', 'SETTLED', 100, '2026-12-01T00:00:00+09:00'
            );
            """
        )
        conn.execute(
            """
            INSERT INTO band_market_posts (
                post_uid, band_id, account_id, is_own_post, post_url, posted_at,
                body_text, scraped_at
            ) VALUES
                ('own:1', 'b1', 'default', 1, 'https://band.us/1', '2026-12-01',
                 '내 글', '2026-12-01'),
                ('ext:2', 'b1', '', 0, 'https://band.us/2', '2026-12-01',
                 '남의 글', '2026-12-01');
            """
        )

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.storage = storage
    runtime.db = db

    deleted = runtime.reset_inventory_ledger()

    backups = list(storage.ledger_db_path.parent.glob("nnos.pre_reset_*.sqlite3"))
    assert len(backups) == 1
    assert deleted.get("band_market_posts_own") == 1

    with db.read_connection() as conn:
        market_count = conn.execute(
            "SELECT COUNT(*) FROM api_usage_log;"
        ).fetchone()[0]
        ext_band_count = conn.execute(
            "SELECT COUNT(*) FROM band_market_posts WHERE is_own_post = 0;"
        ).fetchone()[0]
        own_band_count = conn.execute(
            "SELECT COUNT(*) FROM band_market_posts WHERE is_own_post = 1;"
        ).fetchone()[0]

    assert market_count == 1
    assert ext_band_count == 1
    assert own_band_count == 0
    db.close()


def test_settings_view_exposes_bunjang_live_crawl_button(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = SimpleNamespace(get=lambda _k: "", set=lambda _k, _v: None)
    view = SettingsView(StorageConfig.load(app_root=tmp_path), store)  # type: ignore[arg-type]
    clicked: list[bool] = []
    view.bunjang_live_crawl_requested.connect(lambda: clicked.append(True))
    view.bunjang_live_crawl_button.click()
    assert clicked == [True]
    view.close()
    _ = qapp
