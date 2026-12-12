from __future__ import annotations

import re
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.connection import LedgerDatabase
from nnos.services.band_settlement_service import (
    build_buyer_settlement_groups,
    extract_winner_nickname,
)


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-5a-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "band-settlement.sqlite3")
    yield db
    db.close()


def _sale(post_uid: str, nickname: str, price: int) -> dict[str, object]:
    bid = price // 1_000
    return {
        "post_uid": post_uid,
        "post_url": f"https://www.band.us/band/123/post/{post_uid}",
        "title": f"상품 {post_uid}",
        "sold_price_krw": price,
        "posted_at": "2026-12-12T12:00:00+09:00",
        "matched_sku_id": f"sku-{post_uid}",
        "comments_summary": f"@{nickname} {bid}",
        "is_sold": True,
    }


def test_same_buyer_gets_one_shipping_fee_and_free_shipping_over_threshold() -> None:
    charged = build_buyer_settlement_groups(
        [_sale("a", "buyer", 20_000), _sale("b", "buyer", 30_000)]
    )[0]
    assert charged.item_count == 2
    assert charged.subtotal_krw == 50_000
    assert charged.shipping_fee_krw == 3_500
    assert charged.total_krw == 53_500

    free = build_buyer_settlement_groups(
        [_sale("c", "buyer", 35_000), _sale("d", "buyer", 35_000)]
    )[0]
    assert free.subtotal_krw == 70_000
    assert free.shipping_fee_krw == 0
    assert free.total_krw == 70_000


def test_winner_nickname_extraction_and_unknown_fallback() -> None:
    comments = "@first 8\n@winner 15"
    assert extract_winner_nickname(comments, sold_price_krw=15_000) == "winner"
    assert extract_winner_nickname(comments) == "winner"
    assert extract_winner_nickname("댓글 내용을 확인할 수 없습니다") == "미확인 낙찰자"
    assert extract_winner_nickname(comments, explicit_buyer="direct") == "direct"


def test_damine_notice_does_not_contain_ninety_nine_branding() -> None:
    group = build_buyer_settlement_groups(
        [_sale("damine", "buyer", 10_000)],
        store_name="다미네옷가게",
    )[0]
    assert "@buyer님 낙찰 감사드립니다" in group.notice_text
    assert "상품 합계: 10,000원" in group.notice_text
    assert "총 입금액: 13,500원" in group.notice_text
    assert "나인티나인" not in group.notice_text
    assert "Ninety-Nine" not in group.notice_text


def test_settlement_button_exists_and_hud_views_use_no_raw_sql(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    view = InventoryMatrixView(ledger_db)
    try:
        task = view._task
        if task is not None and task.isRunning():
            task.wait()
        assert view.band_settlement_button.text() == "📦 합배송 정산표"
    finally:
        view.close()

    views_root = Path(__file__).resolve().parents[2] / "src" / "nnos" / "hud" / "views"
    raw_sql = re.compile(r"read_connection\s*\(|write_transaction\s*\(|\.execute\s*\(")
    offenders = [
        path.relative_to(views_root).as_posix()
        for path in views_root.rglob("*.py")
        if raw_sql.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
    _ = qapp
