from __future__ import annotations

import re
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication, QLabel, QPushButton

from nnos.channels.band.shell_band.band_winner_mention import (
    WinnerMentionResult,
    WinnerMentionTarget,
    assert_damine_leader_scope,
    build_winner_mention_targets,
    format_winner_mention_comment,
    post_winner_mentions_batch,
)
from nnos.hud.views.band_workspace_view import (
    BandWorkspaceView,
    WinnerMentionPreviewDialog,
)


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-5b-tests"])


def _row(
    post_uid: str,
    comments: str,
    price: int,
    *,
    confirmed: bool = True,
) -> dict[str, object]:
    return {
        "post_uid": post_uid,
        "post_url": f"https://www.band.us/band/123/post/{post_uid}",
        "title": f"상품 {post_uid}",
        "comments_summary": comments,
        "sold_price_krw": price,
        "is_sold": confirmed,
    }


def test_scope_allows_only_damine_account_one_leader() -> None:
    assert_damine_leader_scope("damine", "default")
    with pytest.raises(PermissionError):
        assert_damine_leader_scope("ninety_nine", "default")
    with pytest.raises(PermissionError):
        assert_damine_leader_scope("damine", "slot2")


def test_targets_exclude_unknown_zero_price_and_unconfirmed_rows() -> None:
    targets = build_winner_mention_targets(
        [
            _row("valid", "@buyer 12", 12_000),
            _row("unknown", "댓글 내용을 확인할 수 없습니다", 9_000),
            _row("zero", "@buyer 0", 0),
            _row("unconfirmed", "@buyer 20", 20_000, confirmed=False),
        ]
    )
    assert len(targets) == 1
    assert targets[0] == WinnerMentionTarget(
        "valid",
        "https://www.band.us/band/123/post/valid",
        "상품 valid",
        "buyer",
        12_000,
    )
    comment = format_winner_mention_comment("buyer", 12_000)
    assert comment == "@buyer 12,000원 낙찰 축하드립니다!"
    assert "나인티나인" not in comment
    assert "Ninety-Nine" not in comment


def test_batch_posts_sequentially_and_aggregates_results() -> None:
    targets = (
        WinnerMentionTarget("one", "https://www.band.us/band/1/post/one", "첫 상품", "a", 1_000),
        WinnerMentionTarget("two", "https://www.band.us/band/1/post/two", "둘 상품", "b", 2_000),
    )
    posted: list[str] = []

    def page_poster(target: WinnerMentionTarget) -> WinnerMentionResult:
        posted.append(target.post_uid)
        status = "POSTED" if target.post_uid == "one" else "FAILED"
        return WinnerMentionResult(
            target.post_url,
            target.buyer_nickname,
            target.winning_price_krw,
            target.post_uid == "one",
            status,
            "" if status == "POSTED" else "test failure",
        )

    results = post_winner_mentions_batch(
        targets,
        store_profile_id="damine",
        account_id="default",
        page_poster=page_poster,
    )
    assert posted == ["one", "two"]
    assert [result.status for result in results] == ["POSTED", "FAILED"]
    assert sum(result.status == "POSTED" for result in results) == 1
    assert sum(result.status == "FAILED" for result in results) == 1


def test_workspace_shows_mention_button_only_for_damine(qapp: QApplication) -> None:
    def make_view(profile: str) -> BandWorkspaceView:
        return BandWorkspaceView(
            QWidgetForTest(),
            QWidgetForTest(),
            profile,
            QPushButton("닫기"),
            QPushButton("열기"),
            QLabel(""),
        )

    damine = make_view("damine")
    ninety_nine = make_view("ninety_nine")
    try:
        assert not damine.winner_mention_button.isHidden()
        assert damine.winner_mention_button.isEnabled()
        assert ninety_nine.winner_mention_button.isHidden()
        assert not ninety_nine.winner_mention_button.isEnabled()
    finally:
        damine.close()
        ninety_nine.close()
    _ = qapp


def test_preview_dialog_countdown_and_cancel_guarantee_no_execution(
    qapp: QApplication,
) -> None:
    called: list[bool] = []
    dialog = WinnerMentionPreviewDialog(
        [
            WinnerMentionTarget(
                "post",
                "https://www.band.us/band/1/post/post",
                "상품",
                "buyer",
                8_000,
            )
        ],
        lambda: called.append(True),
        countdown_seconds=5,
    )
    assert dialog.countdown_label.text() == "5초 후 자동 실행"
    assert dialog.timer.isActive()
    assert dialog.preview_table.item(0, 3).text() == (
        "@buyer 8,000원 낙찰 축하드립니다!"
    )
    dialog.cancel_button.click()
    qapp.processEvents()
    assert dialog.cancelled
    assert not dialog.timer.isActive()
    assert called == []
    dialog.close()


def test_hud_views_keep_zero_raw_sql_calls() -> None:
    views_root = Path(__file__).resolve().parents[2] / "src" / "nnos" / "hud" / "views"
    raw_sql = re.compile(r"read_connection\s*\(|write_transaction\s*\(|\.execute\s*\(")
    offenders = [
        path.relative_to(views_root).as_posix()
        for path in views_root.rglob("*.py")
        if raw_sql.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


class QWidgetForTest(QLabel):
    """Lightweight QWidget subclass accepted by the workspace constructor."""


