from __future__ import annotations

from pathlib import Path

from nnos.channels.band.shell_band.band_winner_mention import (
    DAMINE_MAIN_FEED_URL,
    WinnerMentionTarget,
    post_winner_mention_in_card,
)


def test_damine_main_feed_url_targets_all_posts_feed() -> None:
    assert DAMINE_MAIN_FEED_URL == "https://www.band.us/band/72376285/post"
    assert "/my/post" not in DAMINE_MAIN_FEED_URL


def test_daemon_uses_main_feed_card_inplace_flow() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    daemon_src = (repo_root / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    assert "DAMINE_MAIN_FEED_URL" in daemon_src
    assert "_find_matching_main_feed_card" in daemon_src
    assert "post_winner_mention_in_card(" in daemon_src


def test_post_winner_mention_in_card_scopes_editor_to_card() -> None:
    from test_pr168_damine_winner_mention_test_engine import _FakePage

    page = _FakePage(has_mention_popup=True)
    target = WinnerMentionTarget(
        "post-1",
        DAMINE_MAIN_FEED_URL,
        "Test",
        "정수철",
        8_000,
    )
    res = post_winner_mention_in_card(page, page, target, require_mention_tag=True)
    assert res.status == "POSTED"
    assert res.mention_selected is True
    assert res.comment_text == "@정수철 8"
    assert "보내기" in page.clicks
