"""Regression tests for Band/Bunjang media pipeline overhaul."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from bs4 import BeautifulSoup
from nnos.channels.bunjang.proshop_sync import ProshopSyncMixin
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.intelligence.band_market_parser import (
    _extract_photo_urls,
    _extract_thumbnail,
    extract_post_detail_photo_urls,
    is_non_product_band_image_url,
)
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mobile_pickup_repo import (
    _build_band_photo_entries,
    _split_band_paths,
    list_sku_bunjang_remote_urls,
)


def test_extract_photo_urls_excludes_profile_avatars_and_supports_single_bg_image() -> None:
    html = """
    <article class="cContentsCard">
      <div data-viewname="DProfileImageView">
        <img src="https://coresos-phinf.pstatic.net/a/avatar.jpg?type=s75" />
      </div>
      <div data-viewname="DPostPhotoListView">
        <img src="https://coresos-phinf.pstatic.net/a/prod1.jpg?type=e1280_std" />
        <img src="https://coresos-phinf.pstatic.net/a/prod2.jpg?type=e1280_std" />
      </div>
      <div data-viewname="DCommentListCollectionView">
        <img src="https://coresos-phinf.pstatic.net/a/commenter.jpg?type=f75" />
      </div>
    </article>
    """
    soup = BeautifulSoup(html, "html.parser")
    card = soup.select_one("article")
    urls = _extract_photo_urls(card)
    assert urls == (
        "https://coresos-phinf.pstatic.net/a/prod1.jpg?type=e1280_std",
        "https://coresos-phinf.pstatic.net/a/prod2.jpg?type=e1280_std",
    )
    assert _extract_thumbnail(card) == urls[0]
    assert is_non_product_band_image_url(
        "https://coresos-phinf.pstatic.net/a/avatar.jpg?type=s75"
    )

    bg_html = """
    <article class="cContentsCard">
      <div class="uProfile"><img src="https://coresos-phinf.pstatic.net/a/av.jpg?type=s75" /></div>
      <div class="photoCover" style="background-image: url('https://coresos-phinf.pstatic.net/a/single.jpg?type=e1280_std')"></div>
    </article>
    """
    bg_urls = extract_post_detail_photo_urls(bg_html)
    assert bg_urls == ("https://coresos-phinf.pstatic.net/a/single.jpg?type=e1280_std",)


def test_band_photo_entries_never_truncate_to_one_and_expand_backup_siblings(
    tmp_path: Path,
) -> None:
    backup_dir = tmp_path / "band_backup" / "20261219" / "72376285_99999"
    backup_dir.mkdir(parents=True)
    for idx in range(1, 5):
        (backup_dir / f"{idx:02d}.jpg").write_bytes(b"\xff\xd8\xff\xe0" + bytes([idx]) * 32)

    remote_json = json.dumps(
        [
            "https://coresos-phinf.pstatic.net/a/av.jpg?type=s75",
            "https://coresos-phinf.pstatic.net/a/p1.jpg?type=e1280_std",
            "https://coresos-phinf.pstatic.net/a/p2.jpg?type=e1280_std",
            "https://coresos-phinf.pstatic.net/a/p3.jpg?type=e1280_std",
            "https://coresos-phinf.pstatic.net/a/p4.jpg?type=e1280_std",
        ]
    )
    local_paths, remote_urls = _split_band_paths(str(backup_dir / "01.jpg"), remote_json)
    assert len(local_paths) == 4
    assert len(remote_urls) == 4
    assert all("type=s75" not in u for u in remote_urls)

    # Even when only 1 local path is recorded, 4 remote URLs must yield 4 proxy entries!
    entries = _build_band_photo_entries(
        "damine",
        "72376285_99999",
        [str(backup_dir / "01.jpg")],
        remote_urls,
    )
    assert len(entries) == 4
    assert entries[3]["thumb_url"].endswith("/media/band/72376285_99999/3?size=thumb")


def test_sanitize_band_photo_urls_strips_s75_avatars_from_db(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "band_clean.sqlite3")
    db.migrate()
    repo = BandLedgerRepository(db)

    tiny_avatar = tmp_path / "01.jpg"
    tiny_avatar.write_bytes(b"small-avatar")

    repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="72376285_101",
                post_uid="uid_101",
                post_url="https://www.band.us/band/72376285/post/101",
                title="[95] 나이키 맨투맨",
                list_price_krw=5000,
                post_status="ACTIVE",
                photo_urls=(
                    "https://coresos-phinf.pstatic.net/a/av.jpg?type=s75",
                    "https://coresos-phinf.pstatic.net/a/real.jpg?type=e1280_std",
                ),
            ),
            BandLedgerPost(
                band_pid="72376285_102",
                post_uid="uid_102",
                post_url="https://www.band.us/band/72376285/post/102",
                title="잠시뒤 마감합니다",
                list_price_krw=0,
                post_status="NOTICE",
                thumbnail_path=str(tiny_avatar),
                photo_urls=("https://coresos-phinf.pstatic.net/a/av.jpg?type=s75",),
            ),
        ]
    )

    stats = repo.sanitize_band_photo_urls()
    assert stats["cleaned_rows"] == 2
    assert stats["removed_urls"] == 2

    with db.read_connection() as conn:
        r1 = conn.execute(
            "SELECT photo_urls_json FROM band_ledger_posts WHERE band_pid = '72376285_101'"
        ).fetchone()
        r2 = conn.execute(
            "SELECT photo_urls_json, thumbnail_path FROM band_ledger_posts "
            "WHERE band_pid = '72376285_102'"
        ).fetchone()
    assert json.loads(r1["photo_urls_json"]) == [
        "https://coresos-phinf.pstatic.net/a/real.jpg?type=e1280_std"
    ]
    assert json.loads(r2["photo_urls_json"]) == []
    assert r2["thumbnail_path"] == ""
    assert not tiny_avatar.exists()


def test_bunjang_remote_urls_and_inventory_catalog_photo_fallback(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "bj_media.sqlite3")
    db.migrate()
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, title, brand, size, category,
                state, base_list_price_krw, attributes_json, sourced_at, updated_at
            ) VALUES (
                'sku_bj1', 'NN-BJ1', 'uid_bj1', '[M] 폴로 셔츠', 'POLO', 'M', '상의',
                'LISTED', 25000, '{}', '2026-12-19T01:00:00+09:00', '2026-12-19T01:00:00+09:00'
            );
            """
        )
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id, remote_listing_id,
                remote_url, listed_price_krw, listing_status, channel_payload_json,
                updated_at
            ) VALUES (
                'lst_bj1', 'sku_bj1', 'bunjang', 'default', '460999001',
                'https://m.bunjang.co.kr/products/460999001', 25000, 'ACTIVE', ?,
                '2026-12-19T01:00:00+09:00'
            );
            """,
            (
                json.dumps(
                    {
                        "bunjang_image_url": "https://media.bunjang.co.kr/product/460999001_1_856.jpg",
                        "image_urls": [
                            "https://media.bunjang.co.kr/product/460999001_1_856.jpg",
                            "https://media.bunjang.co.kr/product/460999001_2_856.jpg",
                        ],
                    }
                ),
            ),
        )

    urls = list_sku_bunjang_remote_urls(db, "sku_bj1")
    assert urls == [
        "https://media.bunjang.co.kr/product/460999001_1_856.jpg",
        "https://media.bunjang.co.kr/product/460999001_2_856.jpg",
    ]

    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": SimpleNamespace(db=db)},
        engines={},
    )
    catalog = daemon.get_inventory_catalog("ninety_nine")
    assert len(catalog["items"]) == 1
    item = catalog["items"][0]
    assert item["photo_count"] == 1
    assert len(item["photos"]) == 1
    assert item["thumbnail_url"] == "/api/stores/ninety_nine/media/sku/sku_bj1/0?thumb=1"


def test_bunjang_detail_parser_tracks_expected_image_count() -> None:
    payload = {
        "data": {
            "product": {
                "name": "단일 템플릿 상품",
                "price": 15000,
                "description": "설명",
                "imageUrl": "https://media.bunjang.co.kr/product/12345_1_{res}.jpg",
                "imageCount": 5,
            }
        }
    }
    parsed = ProshopSyncMixin._parse_bunjang_detail_payload("12345", payload)
    assert len(parsed["image_urls"]) == 1
    assert parsed["image_count"] == 5
