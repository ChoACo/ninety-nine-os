"""Regression tests for 40k+ 50-80% AI markdown, 5-7d guard, scheduling, and price edit."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from nnos.channels.band.shell_band.band_publisher import BandPublisher
from nnos.domain.entities import Sku
from nnos.domain.enums import GenderTarget, SkuState
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mobile_rotation_repo import (
    list_bunjang_rotation_candidates,
    update_skus_band_start_price,
)
from nnos.services.cashflow_models import (
    _earliest_band_schedule,
    compute_band_ai_price_with_rationale,
)

_KST = timezone(timedelta(hours=9))


def _make_sku(sku_id: str, title: str, price: int, category: str = "상의") -> Sku:
    return Sku(
        sku_id=sku_id,
        sku_code=sku_id,
        content_uid=sku_id,
        state=SkuState.LISTED,
        title=title,
        brand="POLO",
        size="L",
        category=category,
        gender_target=GenderTarget.MEN,
        base_list_price_krw=price,
    )


def test_band_ai_price_under_40k_base_and_over_40k_50_to_80_markdown() -> None:
    normal_35k = _make_sku("s1", "[L] 폴로 셔츠", 35_000, "상의")
    p1, r1 = compute_band_ai_price_with_rationale(normal_35k, current_price=35_000, age_days=25)
    assert p1 == 5_000
    assert "기본가" in r1

    padding_39k = _make_sku("s2", "[L] 노스페이스 구스 패딩", 39_000, "아우터")
    p2, _ = compute_band_ai_price_with_rationale(padding_39k, current_price=39_000, age_days=25)
    assert p2 == 10_000

    high_40k_new = _make_sku("s3", "[L] 폴로 니트", 40_000, "상의")
    p3, r3 = compute_band_ai_price_with_rationale(high_40k_new, current_price=40_000, age_days=0)
    assert p3 == 20_000
    assert "4만원+" in r3

    high_100k_stale = _make_sku("s4", "[L] 버버리 코트", 100_000, "아우터")
    p4, _ = compute_band_ai_price_with_rationale(
        high_100k_stale,
        current_price=100_000,
        age_days=90,
        views=5,
        likes=0,
        exposure_count=3,
        season_status="OFF_SEASON",
    )
    assert p4 == 20_000  # capped at 80% markdown


def test_bunjang_5_to_7_day_maturity_guard_and_account_slots(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "rot_guard.sqlite3")
    db.migrate()
    now = datetime(2026, 12, 19, 10, 0, tzinfo=_KST)

    def _ins(sku_id: str, title: str, days_ago: int, price: int, views: int, likes: int) -> None:
        listed = (now - timedelta(days=days_ago)).isoformat()
        with db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO skus (
                    sku_id, sku_code, content_uid, title, brand, size, category,
                    state, base_list_price_krw, attributes_json, sourced_at,
                    first_listed_at, updated_at
                ) VALUES (?, ?, ?, ?, 'NIKE', 'L', '상의', 'LISTED', ?, ?, ?, ?, ?);
                """,
                (
                    sku_id,
                    sku_id,
                    sku_id,
                    title,
                    price,
                    f'{{"bunjang_views": {views}, "bunjang_likes": {likes}}}',
                    listed,
                    listed,
                    listed,
                ),
            )

    _ins("sku_new_3d", "[L] 3일차 신상", 3, 45_000, 2, 0)
    _ins("sku_early_5d_cold", "[L] 5일차 저반응", 5, 45_000, 4, 0)
    _ins("sku_early_5d_hot", "[L] 5일차 인기", 5, 45_000, 40, 3)
    _ins("sku_mature_10d", "[L] 10일차 성숙", 10, 50_000, 10, 0)
    _ins("sku_existing_exp", "[L] 기존노출 상품", 2, 30_000, 10, 0)

    # Mark sku_existing_exp as already exposed on Band 8d ago + reserve slots (2 default, 1 slot2)
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO band_rotation_state (
                sku_id, exposure_count, last_posted_at, next_account_slot,
                rotation_status, updated_at
            ) VALUES ('sku_existing_exp', 1, ?, 'default', 'ELIGIBLE', ?);
            """,
            ((now - timedelta(days=8)).isoformat(), now.isoformat()),
        )
        for idx, acc in enumerate(["default", "default", "slot2"], start=1):
            conn.execute(
                """
                INSERT INTO channel_listings (
                    listing_id, sku_id, channel_code, account_id, remote_listing_id,
                    listed_price_krw, listing_status, channel_payload_json, updated_at
                ) VALUES (?, 'sku_mature_10d', 'band', ?, ?, 5000, 'RESERVED', '{}', ?);
                """,
                (f"res_{idx}", acc, f"rpid_{idx}", now.isoformat()),
            )

    res = list_bunjang_rotation_candidates(
        db,
        store_id="ninety_nine",
        sort_by="tier",
        captured_at=now,
    )
    by_id = {it["sku_id"]: it for it in res["items"]}

    assert by_id["sku_new_3d"]["selectable"] is False
    assert "신상 보호" in by_id["sku_new_3d"]["rotation_status_label"]

    assert by_id["sku_early_5d_cold"]["selectable"] is True
    assert "조기 진입" in by_id["sku_early_5d_cold"]["rotation_status_label"]

    assert by_id["sku_early_5d_hot"]["selectable"] is False
    assert "번장 활성" in by_id["sku_early_5d_hot"]["rotation_status_label"]

    assert by_id["sku_existing_exp"]["selectable"] is True
    assert by_id["sku_existing_exp"]["exposure_count"] >= 1

    assert res["account_slots"]["default"]["used"] == 2
    assert res["account_slots"]["default"]["remaining"] == 28
    assert res["account_slots"]["slot2"]["used"] == 1
    assert res["account_slots"]["slot2"]["remaining"] == 29


def test_earliest_band_schedule_honors_explicit_date_with_10m_margin() -> None:
    at_0940 = datetime(2026, 12, 19, 9, 40, tzinfo=_KST)
    dt1 = _earliest_band_schedule(at_0940, hour=10, minute=0, schedule_date_kst="2026-12-19")
    assert dt1.date().isoformat() == "2026-12-19"
    assert (dt1.hour, dt1.minute) == (10, 0)

    at_0955 = datetime(2026, 12, 19, 9, 55, tzinfo=_KST)
    dt2 = _earliest_band_schedule(at_0955, hour=10, minute=0, schedule_date_kst="2026-12-19")
    assert dt2.date().isoformat() == "2026-12-20"


def test_update_rotation_start_prices_fixed_discount_and_ai_reset(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "rot_price.sqlite3")
    db.migrate()
    ts = "2026-12-10T10:00:00+09:00"
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, title, brand, size, category,
                state, base_list_price_krw, attributes_json, sourced_at,
                first_listed_at, updated_at
            ) VALUES ('sku_p1', 'NN-P1', 'uid_p1', '[L] 폴로 코트', 'POLO', 'L', '아우터',
                      'LISTED', 50000, '{}', ?, ?, ?);
            """,
            (ts, ts, ts),
        )

    assert update_skus_band_start_price(db, ["sku_p1"], 18_000) == 1
    with db.read_connection() as conn:
        p_val = conn.execute(
            "SELECT band_list_price_krw FROM skus WHERE sku_id='sku_p1'"
        ).fetchone()[0]
        assert p_val == 18_000

    assert update_skus_band_start_price(db, ["sku_p1"], discount_pct=60) == 1
    with db.read_connection() as conn:
        p_val = conn.execute(
            "SELECT band_list_price_krw FROM skus WHERE sku_id='sku_p1'"
        ).fetchone()[0]
        assert p_val == 20_000

    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": SimpleNamespace(db=db)},
        engines={},
    )
    res = daemon.update_rotation_start_prices(
        "ninety_nine", sku_ids=["sku_p1"], start_price_krw=None
    )
    assert res["ok"] is True
    assert res["updated_count"] == 1
    with db.read_connection() as conn:
        p_val = conn.execute(
            "SELECT band_list_price_krw FROM skus WHERE sku_id='sku_p1'"
        ).fetchone()[0]
        assert p_val == 0


def test_band_publisher_matches_date_value() -> None:
    target = datetime(2026, 12, 20, 10, 0, tzinfo=_KST)
    assert BandPublisher._matches_date_value("2026. 12. 20.", target) is True
    assert BandPublisher._matches_date_value("2026년 12월 20일", target) is True
    assert BandPublisher._matches_date_value("2026. 12. 19.", target) is False
