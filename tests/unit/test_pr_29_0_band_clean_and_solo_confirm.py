from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QMessageBox

from nnos.channels.band.shell_band.band_sold_scanner import _extract_article_comments
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.intelligence.band_market_learner import (
    BandHistoryCollector,
    clean_band_comment_text,
    evaluate_band_sale_signal,
)
from nnos.ledger.band_learning_repo import BandMarketPost
from nnos.ledger.connection import LedgerDatabase


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-29-0-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "band-clean-solo.sqlite3")
    yield db
    db.close()


def _finish_view_task(view: InventoryMatrixView) -> None:
    task = view._task
    if task is not None and task.isRunning():
        task.wait()
    QApplication.processEvents()


def _band_row(
    title: str,
    status: str,
    *,
    matched_sku_id: str = "",
    post_url: str | None = None,
) -> dict[str, object]:
    return {
        "account_id": "default",
        "status_label": status,
        "sold_price_krw": 8_000,
        "list_price_krw": 12_000,
        "posted_at": "2026-12-11T10:00:00+09:00",
        "title": title,
        "size": "M",
        "comment_count": 1,
        "winning_or_last_comment": "8",
        "post_url": post_url or f"https://www.band.us/band/123/post/{title}",
        "is_sold": status in {"판매확정", "판매확정 완료"},
        "matched_sku_id": matched_sku_id,
        "matched_sku_title": "매칭 상품" if matched_sku_id else "",
        "match_rationale": "테스트 매칭" if matched_sku_id else "미매칭",
    }


def test_comment_cleaner_and_sale_signal_remove_band_menu_text() -> None:
    dirty = "주소 복사 이 멤버의 댓글 차단하기 신고하기 댓글 삭제 번역 보기 5천원"
    assert clean_band_comment_text(dirty) == "5천원"
    signal = evaluate_band_sale_signal(dirty, comment_count=1, list_price_krw=12_000)
    assert signal.winning_or_last_comment == "5천원"
    article = BeautifulSoup(
        """
        <article>
          <div data-viewname="DPostCommentMainView">
            <ul data-viewname="DCommentListCollectionView">
              <li>주소 복사 이 멤버의 댓글 차단하기 신고하기 댓글 삭제 번역 보기 5천원</li>
            </ul>
          </div>
        </article>
        """,
        "html.parser",
    ).article
    assert _extract_article_comments(article) == ["5천원"]


def test_band_scope_and_both_select_all_checkboxes(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    view = InventoryMatrixView(ledger_db)
    try:
        _finish_view_task(view)
        view._render_band_rows(
            [
                _band_row("matched", "낙찰 확정", matched_sku_id="sku-1"),
                _band_row("solo", "입찰 후보"),
                _band_row("completed", "판매확정 완료"),
            ],
            confirmed_sales={},
        )

        view.band_status_filter_buttons["POSTED"].click()
        assert view.band_sold_table.rowCount() == 2
        for scope, expected in (("ALL", 2), ("MATCHED", 1), ("BAND_ONLY", 1)):
            view.band_match_scope_combo.setCurrentIndex(
                view.band_match_scope_combo.findData(scope)
            )
            assert view.band_sold_table.rowCount() == expected

        view.band_status_filter_buttons["SOLD"].click()
        assert view.band_sold_table.rowCount() == 1
        completed_checkbox = view.band_sold_table.item(0, 0)
        assert completed_checkbox is not None
        assert completed_checkbox.checkState() == Qt.CheckState.Unchecked
        assert not completed_checkbox.flags() & Qt.ItemFlag.ItemIsEnabled

        view.band_status_filter_buttons["POSTED"].click()
        view.band_match_scope_combo.setCurrentIndex(
            view.band_match_scope_combo.findData("ALL")
        )
        view.band_select_all_checkbox.click()
        assert view.band_sold_table.item(0, 0).checkState() == Qt.CheckState.Checked
        assert view.band_sold_table.item(1, 0).checkState() == Qt.CheckState.Checked
        view.band_select_all_checkbox.click()
        assert all(
            view.band_sold_table.item(row, 0).checkState() == Qt.CheckState.Unchecked
            for row in range(2)
        )

        reconcile_rows = [
            {
                "sku_id": "sku-1",
                "title": "상품 1",
                "brand": "브랜드",
                "sales_platform": "번개장터",
                "final_sold_price": 10_000,
                "sold_at": "2026-12-11",
                "bunjang_pid": "pid-1",
                "bunjang_status": "ACTIVE",
                "reconcile_label": "확인",
                "reconcile_code": "OK_BJ_SOLD",
            },
            {
                "sku_id": "sku-2",
                "title": "상품 2",
                "brand": "브랜드",
                "sales_platform": "네이버밴드 (단독)",
                "final_sold_price": 12_000,
                "sold_at": "2026-12-11",
                "bunjang_pid": "",
                "bunjang_status": "미등록",
                "reconcile_label": "정상 (밴드 단독)",
                "reconcile_code": "OK_BAND_ONLY",
            },
        ]
        view._render_sold_reconcile_rows(reconcile_rows)
        view.sold_reconcile_select_all_checkbox.click()
        assert all(
            view.sold_reconcile_table.item(row, 0).checkState()
            == Qt.CheckState.Checked
            for row in range(2)
        )
        view.sold_reconcile_select_all_checkbox.click()
        assert all(
            view.sold_reconcile_table.item(row, 0).checkState()
            == Qt.CheckState.Unchecked
            for row in range(2)
        )
    finally:
        _finish_view_task(view)
        view.close()
    _ = qapp


def test_band_only_confirmation_persists_and_appears_in_reconcile(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    post_url = "https://www.band.us/band/123/post/solo-confirm"
    with ledger_db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO band_market_posts (
                post_uid, band_id, account_id, is_own_post, post_url, posted_at,
                body_text, brand, size, gender_target, category, list_price_krw,
                comment_count, comments_summary, is_sold, sold_price_krw,
                unsold_reason, scraped_at
            ) VALUES (?, '123', 'default', 1, ?, ?, ?, '테스트브랜드', 'M',
                      'UNISEX', '의류', 12_000, 1, ?, 0, NULL, '', ?);
            """,
            (
                "solo-confirm",
                post_url,
                "2026-12-11T10:00:00+09:00",
                "테스트브랜드 자켓\n판매합니다",
                "주소 복사 이 멤버의 댓글 차단하기 신고하기 댓글 삭제 번역 보기 5",
                "2026-12-11T10:01:00+09:00",
            ),
        )

    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    monkeypatch.setattr(QMessageBox, "information", lambda *_args, **_kwargs: None)
    view = InventoryMatrixView(ledger_db, runtime=SimpleNamespace())
    try:
        _finish_view_task(view)
        view.session_tabs.setCurrentIndex(2)
        view._refresh_band_sold_table()
        view.band_status_filter_buttons["SOLD"].click()
        assert view.band_sold_table.rowCount() == 1
        assert view.band_sold_table.item(0, 6).text() == "5"
        checkbox = view.band_sold_table.item(0, 0)
        assert checkbox is not None
        checkbox.setCheckState(Qt.CheckState.Checked)

        view._confirm_selected_band_sales()
        _finish_view_task(view)
        view._refresh_band_sold_table()

        with ledger_db.read_connection() as conn:
            saved = conn.execute(
                """
                SELECT is_sold, sold_price_krw, unsold_reason
                FROM band_market_posts WHERE post_url = ?;
                """,
                (post_url,),
            ).fetchone()
        assert saved is not None
        assert saved["is_sold"] == 1
        assert saved["sold_price_krw"] == 5_000
        assert saved["unsold_reason"] == "CONFIRMED_BAND_ONLY"

        collector = BandHistoryCollector(ledger_db, thumb_root=Path("."))
        collector._finalize(
            [
                BandMarketPost(
                    post_uid="solo-confirm",
                    post_url=post_url,
                    posted_at="2026-12-11T10:00:00+09:00",
                    account_id="default",
                    is_own_post=1,
                    body_text="테스트브랜드 자켓\n판매합니다",
                    brand="테스트브랜드",
                    size="M",
                    list_price_krw=12_000,
                    comment_count=1,
                    comments_summary="5",
                    is_sold=1,
                    sold_price_krw=9_000,
                    scraped_at="2026-12-11T10:02:00+09:00",
                )
            ],
            scope="MY_POSTS_30D",
            started_at="2026-12-11T10:02:00+09:00",
            days=30,
            progress_callback=None,
        )
        with ledger_db.read_connection() as conn:
            preserved = conn.execute(
                """
                SELECT is_sold, sold_price_krw, unsold_reason
                FROM band_market_posts WHERE post_url = ?;
                """,
                (post_url,),
            ).fetchone()
        assert preserved is not None
        assert preserved["is_sold"] == 1
        assert preserved["sold_price_krw"] == 5_000
        assert preserved["unsold_reason"] == "CONFIRMED_BAND_ONLY"

        view._refresh_band_sold_table()
        solo_row = next(row for row in view._band_all_rows if row["post_url"] == post_url)
        assert solo_row["status_label"] == "판매확정"
        assert solo_row["match_rationale"] == "밴드 단독 판매확정"
        displayed_checkbox = next(
            view.band_sold_table.item(row, 0)
            for row in range(view.band_sold_table.rowCount())
            if view.band_sold_table.item(row, 4).text() == "테스트브랜드 자켓"
        )
        assert not displayed_checkbox.flags() & Qt.ItemFlag.ItemIsEnabled

        view.session_tabs.setCurrentIndex(3)
        reconcile = next(
            row
            for row in view._sold_reconcile_all_rows
            if row.get("post_url") == post_url
        )
        assert reconcile["sales_platform"] == "네이버밴드 (단독)"
        assert reconcile["bunjang_status"] == "미등록"
        assert reconcile["reconcile_label"] == "정상 (밴드 단독)"
        assert view.sold_reconcile_table.rowCount() == 1
        assert view.sold_reconcile_table.item(0, 3).text() == "네이버밴드 (단독)"
        assert view.sold_reconcile_table.item(0, 7).text() == "미등록"
        assert view.sold_reconcile_table.item(0, 8).text() == "정상 (밴드 단독)"
    finally:
        _finish_view_task(view)
        view.close()
    _ = qapp
