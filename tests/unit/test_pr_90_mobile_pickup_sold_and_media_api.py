"""Unit & API tests for PR-90: Mobile Store Pickup Sold List, Buyer Grouping & Media Proxy."""

from __future__ import annotations

import io
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from PIL import Image

from nnos.hub.media_proxy import clear_media_cache, render_media_bytes, resolve_safe_media_path
from nnos.hub.web import load_web_asset
from nnos.ledger.mobile_pickup_repo import (
    list_band_media_files,
    list_sku_media_files,
    list_sold_pickup_items,
    resolve_period_start_date,
    set_pickup_mark,
)

KST = timezone(timedelta(hours=9))
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "src" / "nnos" / "ledger" / "migrations"


class _MiniDb:
    """Lightweight SQLite wrapper applying all repo migrations for isolated testing."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        conn = sqlite3.connect(str(db_path))
        try:
            for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                conn.executescript(sql_file.read_text(encoding="utf-8"))
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def read_connection(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_connection(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def _create_sample_image(path: Path, size: tuple[int, int] = (1200, 900)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color=(42, 130, 210))
    img.save(path, format="JPEG", quality=90)
    return path


def _seed_sample_store(
    tmp_path: Path,
    *, 
    captured_at: datetime | None = None,
) -> tuple[_MiniDb, Path, datetime]:
    app_root = tmp_path / "store_data"
    app_root.mkdir(parents=True, exist_ok=True)
    db = _MiniDb(app_root / "nnos.sqlite3")
    now = captured_at or datetime(2026, 4, 15, 14, 30, 0, tzinfo=KST)

    p1 = _create_sample_image(app_root / "media" / "sku_001_1.jpg", (1200, 900))
    p2 = _create_sample_image(app_root / "media" / "sku_001_2.jpg", (1000, 1000))
    p3 = _create_sample_image(app_root / "band_backup" / "bp_002.jpg", (900, 1200))
    p_bj = _create_sample_image(app_root / "media" / "sku_bj_1.jpg", (1400, 1050))

    with db.write_connection() as conn:
        # SKU linked to Band sold post
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, state, title, brand, size,
                sourcing_cost_krw, base_list_price_krw, final_sold_price, sold_channel,
                sourced_at, sold_at, updated_at
            ) VALUES (?, ?, ?, 'SOLD', ?, ?, ?, 10000, 45000, 38000, 'band', ?, ?, ?);
            """,
            (
                "sku-1",
                "NN-001",
                "uid-1",
                "폴로 랄프로렌 옥스포드 셔츠",
                "Polo Ralph Lauren",
                "L",
                now.isoformat(),
                now.isoformat(),
                now.isoformat(),
            ),
        )
        conn.execute(
            """
            INSERT INTO sku_media (
                media_id, sku_id, sort_order, shot_type, media_role,
                original_path, original_sha256, is_primary, created_at
            ) VALUES
                ('m-1', 'sku-1', 0, 'FRONT', 'ORIGINAL', ?, 'sha1', 1, ?),
                ('m-2', 'sku-1', 1, 'BACK', 'ORIGINAL', ?, 'sha2', 0, ?);
            """,
            (str(p1), now.isoformat(), str(p2), now.isoformat()),
        )
        conn.execute(
            """
            INSERT INTO cross_channel_links (
                link_id, sku_id, channel_code, remote_pid, verified_at
            ) VALUES ('lnk-1', 'sku-1', 'band', 'bp-001', ?);
            """,
            (now.isoformat(),),
        )
        # Two Band posts won by same buyer (@민수) for combined shipping
        conn.execute(
            """
            INSERT INTO band_ledger_posts (
                band_pid, post_uid, post_url, title, brand, size,
                list_price_krw, sold_price_krw, post_status,
                buyer_name, comments_summary, thumbnail_path, photo_urls_json,
                posted_at, updated_at
            ) VALUES
                ('bp-001', 'u1', 'https://band.us/p/1', '폴로 옥스포드 셔츠', 'Polo', 'L',
                 45000, 38000, 'SOLD', '민수', '@민수 38,000', '', '[]', ?, ?),
                ('bp-002', 'u2', 'https://band.us/p/2', '리바이스 501 데님', 'Levis', '32',
                 40000, 35000, 'SOLD', '', '@철수 30,000 / @민수 35,000', ?, '[]', ?, ?),
                ('bp-old', 'u3', 'https://band.us/p/3', '지난주 자켓', 'Carhartt', 'XL',
                 60000, 52000, 'SOLD', '영희', '@영희 52,000', '', '[]', ?, ?);
            """,
            (
                now.isoformat(),
                now.isoformat(),
                str(p3),
                (now - timedelta(days=1)).isoformat(),
                (now - timedelta(days=1)).isoformat(),
                (now - timedelta(days=10)).isoformat(),
                (now - timedelta(days=10)).isoformat(),
            ),
        )

        # Bunjang-sold SKU (also cross-linked to a Band post that must be excluded from Band)
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, state, title, brand, size,
                sourcing_cost_krw, base_list_price_krw, final_sold_price, sold_channel,
                sourced_at, sold_at, updated_at
            ) VALUES (?, ?, ?, 'SOLD', ?, ?, ?, 15000, 69000, 65000, 'bunjang', ?, ?, ?);
            """,
            (
                "sku-bj",
                "NN-205",
                "uid-bj",
                "버버리 트렌치 코트",
                "Burberry",
                "100",
                now.isoformat(),
                now.isoformat(),
                now.isoformat(),
            ),
        )
        conn.execute(
            """
            INSERT INTO sku_media (
                media_id, sku_id, sort_order, shot_type, media_role,
                original_path, original_sha256, is_primary, created_at
            ) VALUES ('m-bj', 'sku-bj', 0, 'FRONT', 'ORIGINAL', ?, 'shabj', 1, ?);
            """,
            (str(p_bj), now.isoformat()),
        )
        conn.execute(
            """
            INSERT INTO sale_outcomes (
                outcome_id, sku_id, channel_code, brand, category, size,
                initial_list_price_krw, final_sold_price_krw, sold_at, source
            ) VALUES ('so-bj', 'sku-bj', 'BUNJANG', 'Burberry', '아우터', '100',
                      69000, 65000, ?, 'BUNJANG_SYNC');
            """,
            (now.isoformat(),),
        )
        # Cross-linked Band post for Bunjang-sold SKU should NOT appear in Band sold pickup
        conn.execute(
            """
            INSERT INTO cross_channel_links (
                link_id, sku_id, channel_code, remote_pid, verified_at
            ) VALUES ('lnk-bj', 'sku-bj', 'band', 'bp-bj-dup', ?);
            """,
            (now.isoformat(),),
        )
        conn.execute(
            """
            INSERT INTO band_ledger_posts (
                band_pid, post_uid, post_url, title, brand, size,
                list_price_krw, sold_price_krw, post_status, posted_at, updated_at
            ) VALUES ('bp-bj-dup', 'ubj', 'https://band.us/p/dup', '버버리 중복', 'Burberry', '100',
                      69000, 65000, 'SOLD', ?, ?);
            """,
            (now.isoformat(), now.isoformat()),
        )

    return db, app_root, now


def test_period_resolution_and_band_buyer_grouping(tmp_path: Path) -> None:
    db, _app_root, now = _seed_sample_store(tmp_path)

    assert resolve_period_start_date("today", now) == "2026-04-15"
    assert resolve_period_start_date("3d", now) == "2026-04-13"
    assert resolve_period_start_date("7d", now) == "2026-04-09"
    assert resolve_period_start_date("month", now) == "2026-04-01"

    # 7d Band sold: should include bp-001 and bp-002 (both @민수), exclude bp-old and bp-bj-dup
    band_7d = list_sold_pickup_items(
        db, store_id="ninety_nine", channel="band", period="7d", captured_at=now
    )
    assert band_7d["total_count"] == 2
    assert band_7d["remaining_count"] == 2
    assert band_7d["total_revenue_krw"] == 73_000
    assert len(band_7d["buyer_groups"]) == 1
    grp = band_7d["buyer_groups"][0]
    assert grp["buyer_nickname"] == "민수"
    assert grp["item_count"] == 2
    assert grp["subtotal_krw"] == 73_000
    # bp-001 is linked to sku-1 with 2 photos
    bp1 = next(it for it in band_7d["items"] if it["band_pid"] == "bp-001")
    assert bp1["sku_code"] == "NN-001"
    assert bp1["photo_count"] == 2
    assert "/media/sku/sku-1/0?size=thumb" in bp1["thumbnail_url"]

    # Month Band sold includes bp-old (@영희)
    band_month = list_sold_pickup_items(
        db, store_id="ninety_nine", channel="band", period="month", captured_at=now
    )
    assert band_month["total_count"] == 3
    assert len(band_month["buyer_groups"]) == 2


def test_pickup_checkbox_persistence_and_bunjang_sold(tmp_path: Path) -> None:
    db, _app_root, now = _seed_sample_store(tmp_path)

    # Mark bp-001 as picked up -> should move to bottom below unchecked bp-002
    res = set_pickup_mark(db, channel_code="band", item_key="bp-001", picked_up=True)
    assert res["picked_up"] is True

    band_7d = list_sold_pickup_items(
        db, store_id="ninety_nine", channel="band", period="7d", captured_at=now
    )
    assert band_7d["picked_up_count"] == 1
    assert band_7d["remaining_count"] == 1
    assert [it["item_key"] for it in band_7d["items"]] == ["bp-002", "bp-001"]
    assert band_7d["items"][-1]["picked_up"] is True

    # Bunjang sold pickup
    bj_today = list_sold_pickup_items(
        db, store_id="ninety_nine", channel="bunjang", period="today", captured_at=now
    )
    assert bj_today["total_count"] == 1
    assert bj_today["buyer_groups"] == []
    item = bj_today["items"][0]
    assert item["sku_code"] == "NN-205"
    assert item["brand"] == "Burberry"
    assert item["sold_price_krw"] == 65_000
    assert item["photo_count"] == 1


def test_media_proxy_resize_and_path_traversal_guard(tmp_path: Path) -> None:
    clear_media_cache()
    db, app_root, _now = _seed_sample_store(tmp_path)
    outside = _create_sample_image(tmp_path / "outside_secret.jpg", (400, 400))

    sku_files = list_sku_media_files(db, "sku-1")
    assert len(sku_files) == 2
    band_files = list_band_media_files(db, "bp-002")
    assert len(band_files) == 1

    # Safe inside root
    safe = resolve_safe_media_path(sku_files[0], [app_root])
    assert safe is not None and safe.is_file()

    # Path traversal / outside root blocked
    assert resolve_safe_media_path(str(outside), [app_root]) is None
    assert resolve_safe_media_path("../outside_secret.jpg", [app_root]) is None

    # Thumbnail resize vs original
    thumb_bytes, thumb_mime = render_media_bytes(safe, size="thumb", max_dim=480)
    assert thumb_mime == "image/jpeg"
    with Image.open(io.BytesIO(thumb_bytes)) as im:
        assert max(im.size) <= 480

    orig_bytes, orig_mime = render_media_bytes(safe, size="orig")
    assert orig_mime == "image/jpeg"
    with Image.open(io.BytesIO(orig_bytes)) as im:
        assert im.size == (1200, 900)


def test_mobile_pwa_contains_pickup_tab_and_lightbox() -> None:
    asset = load_web_asset("/")
    assert asset is not None
    html = asset[0].decode("utf-8")
    for marker in (
        'id="viewPickup"',
        'id="pickupChBand"',
        'id="pickupChBunjang"',
        'id="buyerGroupToggle"',
        'id="lightbox"',
        "/pickup/sold",
        "/pickup/toggle",
        "pickup_updated",
    ):
        assert marker in html


def test_hub_api_pickup_and_media_endpoints(tmp_path: Path) -> None:
    try:
        from nnos.hub.api_server import HubApiServer
        from nnos.hub.daemon import HeadlessHubDaemon
    except SyntaxError:
        pytest.skip("Python 3.12 syntax in transitive channel imports requires Python 3.12")

    from nnos.domain.entities import kst_now

    db, app_root, _now = _seed_sample_store(tmp_path, captured_at=kst_now())
    runtime = SimpleNamespace(db=db, storage=SimpleNamespace(app_root=app_root))
    fake_engine = SimpleNamespace(
        telemetry_status=lambda: {"state": "IDLE"},
        recent_activity=lambda limit=20: [],
        _gears=(),
    )
    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": runtime},
        engines={"ninety_nine": fake_engine},
    )
    server = HubApiServer(daemon, host="127.0.0.1", port=0, api_token="test-tok")
    host, port = server.start()
    base = f"http://{host}:{port}"
    try:
        # 1. GET pickup/sold
        req = Request(
            f"{base}/api/stores/ninety_nine/pickup/sold?channel=band&period=month",
            headers={"Authorization": "Bearer test-tok"},
        )
        with urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["total_count"] >= 1

        # 2. POST pickup/toggle
        toggle_req = Request(
            f"{base}/api/stores/ninety_nine/pickup/toggle",
            data=json.dumps(
                {"channel_code": "band", "item_key": "bp-001", "picked_up": True}
            ).encode("utf-8"),
            headers={
                "Authorization": "Bearer test-tok",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urlopen(toggle_req, timeout=5) as resp:
            toggled = json.loads(resp.read().decode("utf-8"))
        assert toggled["picked_up"] is True

        # 3. GET media thumb via ?token= (for <img> tags)
        with urlopen(
            f"{base}/api/stores/ninety_nine/media/sku/sku-1/0?size=thumb&token=test-tok",
            timeout=5,
        ) as resp:
            assert resp.headers.get("Content-Type") == "image/jpeg"
            img_bytes = resp.read()
        with Image.open(io.BytesIO(img_bytes)) as im:
            assert max(im.size) <= 480

        # 4. Unauthorized media request fails with 401
        with pytest.raises(HTTPError) as exc_info:
            urlopen(f"{base}/api/stores/ninety_nine/media/sku/sku-1/0?size=thumb", timeout=5)
        assert exc_info.value.code == 401
    finally:
        server.stop()
