"""PR-186: Suppress background Band tab pruning during 4-tab parallel uploader scan."""
from __future__ import annotations

from pathlib import Path

import pytest

from nnos.channels.band.shell_band.band_session import (
    BandSession,
    acquire_band_page,
    is_band_tab_pruning_suppressed,
    suppress_band_tab_pruning,
)


class _DummyOpener:
    def __init__(self) -> None:
        self.closed_urls: list[str] = []

    def open(self, url: str, timeout: int = 1):
        self.closed_urls.append(url)
        return self

    def close(self) -> None:
        return None


class _FakePage:
    def __init__(self, url: str) -> None:
        self.url = url
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


class _FakeContext:
    def __init__(self, pages: list[_FakePage]) -> None:
        self.pages = pages

    def new_page(self) -> _FakePage:
        page = _FakePage("about:blank")
        self.pages.append(page)
        return page


def test_suppress_band_tab_pruning_protects_4_uploader_tabs(tmp_path: Path) -> None:
    session = BandSession(root=tmp_path)
    opener = _DummyOpener()
    session._opener = opener  # type: ignore[assignment]
    pages = [
        {"type": "page", "id": "t0", "url": "https://www.band.us/band/72376285/post"},
        {"type": "page", "id": "t1", "url": "https://www.band.us/band/72376285/member/AAA/post"},
        {"type": "page", "id": "t2", "url": "https://www.band.us/band/72376285/member/BBB/post"},
        {"type": "page", "id": "t3", "url": "https://www.band.us/band/72376285/member/CCC/post"},
    ]

    assert not is_band_tab_pruning_suppressed()
    with suppress_band_tab_pruning():
        assert is_band_tab_pruning_suppressed()
        with suppress_band_tab_pruning():
            session._prune_extra_http_tabs(9222, pages)
        assert is_band_tab_pruning_suppressed()
        session._prune_extra_http_tabs(9222, pages)
    assert not is_band_tab_pruning_suppressed()
    assert opener.closed_urls == []

    # After guard exits, normal pruning resumes.
    session._prune_extra_http_tabs(9222, pages)
    assert len(opener.closed_urls) == 3


def test_suppress_band_tab_pruning_releases_on_exception() -> None:
    with pytest.raises(RuntimeError, match="boom"):
        with suppress_band_tab_pruning():
            assert is_band_tab_pruning_suppressed()
            raise RuntimeError("boom")
    assert not is_band_tab_pruning_suppressed()


def test_acquire_band_page_skips_closing_siblings_while_suppressed() -> None:
    p1 = _FakePage("https://www.band.us/band/72376285/post")
    p2 = _FakePage("https://www.band.us/band/72376285/member/AAA/post")
    p3 = _FakePage("https://www.band.us/band/72376285/member/BBB/post")
    ctx = _FakeContext([p1, p2, p3])

    with suppress_band_tab_pruning():
        primary = acquire_band_page(ctx, "https://www.band.us/band/72376285/post")
        assert primary is p1
        assert not p2.closed
        assert not p3.closed
