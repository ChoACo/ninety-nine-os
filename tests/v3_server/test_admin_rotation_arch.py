"""Architecture and regression tests for Admin Rotation Tab (rotation.js + backend)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from nnos.domain.entities import Sku, kst_now
from nnos.domain.enums import GenderTarget, SkuState
from nnos.intelligence.band_market_pricer import BandLearnedPricer
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mobile_rotation_repo import (
    list_bunjang_rotation_candidates,
    update_skus_band_start_price,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
KST = timezone(timedelta(hours=9))


def _make_db(tmp_path: Path) -> LedgerDatabase:
    return LedgerDatabase(tmp_path / "rot_test.db")


def _seed_sku(
    db: LedgerDatabase,
    sku_id: str,
    *,
    attrs_json: str = "{}",
    base_price: int = 30_000,
    bunjang_price: int = 30_000,
) -> None:
    ts = kst_now().isoformat()
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, state, title, brand, size, category,
                gender_target, base_list_price_krw, band_list_price_krw,
                attributes_json, sourced_at, first_listed_at, updated_at
            ) VALUES (?, ?, ?, 'LISTED', ?, 'POLO', 'L', '자켓', 'MEN', ?, 0, ?, ?, ?, ?);
            """,
            (
                sku_id,
                sku_id.upper(),
                sku_id,
                f"테스트 상품 {sku_id}",
                base_price,
                attrs_json,
                ts,
                ts,
                ts,
            ),
        )
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id, remote_listing_id,
                listed_price_krw, listing_status, channel_payload_json, updated_at
            ) VALUES (?, ?, 'bunjang', 'default', ?, ?, 'ACTIVE', '{}', ?);
            """,
            (f"lst_bj_{sku_id}", sku_id, f"pid_{sku_id}", bunjang_price, ts),
        )


def test_update_skus_band_start_price_handles_empty_attrs_and_logs_audit(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    _seed_sku(db, "sku_plain", attrs_json="{}", bunjang_price=40_000)
    _seed_sku(db, "sku_empty", attrs_json="", bunjang_price=50_000)
    _seed_sku(db, "sku_json", attrs_json='{"note":"ok"}', bunjang_price=60_000)

    updated = update_skus_band_start_price(
        db, ["sku_plain", "sku_empty", "sku_json"], discount_pct=50.0
    )
    assert updated == 3

    # Manual price & reset
    assert update_skus_band_start_price(db, ["sku_plain"], start_price_krw=12_000) == 1
    assert update_skus_band_start_price(db, ["sku_plain"], start_price_krw=None) == 1

    with db.read_connection() as conn:
        rows = conn.execute(
            "SELECT sku_id, band_list_price_krw, attributes_json FROM skus ORDER BY sku_id"
        ).fetchall()
        by_id = {r["sku_id"]: r for r in rows}
        assert by_id["sku_empty"]["band_list_price_krw"] == 25_000
        assert by_id["sku_json"]["band_list_price_krw"] == 30_000
        assert by_id["sku_plain"]["band_list_price_krw"] == 0

        events = conn.execute(
            "SELECT event_type, actor, payload_json FROM sku_events WHERE sku_id = 'sku_plain'"
        ).fetchall()
        assert len(events) == 3
        assert all(ev["event_type"] == "SKU_EDITED" for ev in events)
        assert all(ev["actor"] == "admin_rotation" for ev in events)


def test_rotation_candidates_include_photos_false_and_bulk_band_listings(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    _seed_sku(db, "sku_a", bunjang_price=45_000)
    ts = kst_now().isoformat()
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO sku_media (
                media_id, sku_id, sort_order, is_primary,
                original_path, original_sha256, created_at
            ) VALUES ('m1', 'sku_a', 0, 1, 'dummy.jpg', 'deadbeef', ?);
            """,
            (ts,),
        )
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id,
                listed_price_krw, listing_status, channel_payload_json, updated_at
            ) VALUES ('lst_band_a', 'sku_a', 'band', 'default', 15000, 'RESERVED',
                      '{"scheduled_for_kst":"2099-01-01T10:00:00+09:00"}', ?);
            """,
            (ts,),
        )

    res = list_bunjang_rotation_candidates(
        db,
        store_id="ninety_nine",
        sort_by="tier",
        include_photos=False,
        captured_at=datetime(2026, 12, 20, 12, 0, tzinfo=KST),
    )
    assert res["returned_count"] == 1
    item = res["items"][0]
    assert item["sku_id"] == "sku_a"
    assert item["photos"] == []
    assert item["photo_count"] == 1
    assert item["thumbnail_url"] == "/api/stores/ninety_nine/media/sku/sku_a/0?size=thumb"
    assert item["selectable"] is False
    assert res["reserved_summary"]["count"] == 1


def test_band_learned_pricer_vectorized_matches_expected_output(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    now = datetime(2026, 12, 20, 12, 0, tzinfo=KST)
    ts = now.isoformat()
    with db.write_transaction() as conn:
        for i in range(3):
            conn.execute(
                """
                INSERT INTO band_market_posts (
                    post_uid, band_id, account_id, is_own_post, post_url, posted_at,
                    body_text, brand, category, gender_target, size,
                    list_price_krw, sold_price_krw, is_sold, scraped_at
                ) VALUES (?, 'band_1', 'default', 1, ?, ?, '폴로 자켓', 'POLO', '자켓',
                          'MEN', 'L', 12000, 12000, 1, ?);
                """,
                (f"bp_{i}", f"https://band.us/p/{i}", ts, ts),
            )
    pricer = BandLearnedPricer(db, clock=lambda: now)
    sku = Sku(
        sku_id="s1",
        sku_code="S1",
        content_uid="s1",
        state=SkuState.LISTED,
        title="폴로 자켓",
        brand="POLO",
        size="L",
        category="자켓",
        gender_target=GenderTarget.MEN,
    )
    pricer.prepare([sku], days=60)
    # Inject synthetic matrix to exercise vectorized @ path
    pricer._cache_vector_dim = 4
    pricer._cache_vector_matrix = np.ones((3, 4), dtype=np.float32) * 0.5
    pricer._sku_vectors["s1"] = np.ones(4, dtype=np.float32) * 0.5

    rec = pricer.recommend(sku)
    assert rec.learned is True
    assert rec.price_krw == 12_000
    assert rec.sold_samples == 3


def test_rotation_js_static_invariants() -> None:
    js_path = REPO_ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "tabs" / "rotation.js"
    text = js_path.read_text(encoding="utf-8")
    assert "include_photos=false" in text
    assert "getRotationPhotoUrls" in text
    assert "/media/sku/${skuId}/${i}?size=orig" in text
    assert "rotResultsHost" in text
    assert "rotJobHost" in text
    assert "c.selectable !== false" in text
    assert "item.selectable === false" in text
    assert "client.invalidateCache(`/api/stores/${sid}/rotation/`)" in text
    assert "22:00 비상 열기" in text
    assert "21:00/21:30" not in text
