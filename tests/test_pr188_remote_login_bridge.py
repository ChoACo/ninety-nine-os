"""PR-188: Server PC remote Chrome CDP login bridge and Main PC OS routing."""
from __future__ import annotations

from nnos.hub.remote_login_bridge import (
    VIEWPORT_HEIGHT,
    VIEWPORT_WIDTH,
    clamp_viewport_coord,
    is_allowed_remote_login_url,
)
from nnos.hub.web import load_web_asset


def test_remote_login_url_allowlist_and_coord_clamping() -> None:
    assert is_allowed_remote_login_url("https://www.band.us/band/72376285/post")
    assert is_allowed_remote_login_url("https://nid.naver.com/nidlogin.login")
    assert is_allowed_remote_login_url("https://proshop.bunjang.co.kr/")
    assert not is_allowed_remote_login_url("https://evil.example.com/phish")
    assert not is_allowed_remote_login_url("file:///etc/passwd")

    assert clamp_viewport_coord(-50, max_value=VIEWPORT_WIDTH) == 0
    assert clamp_viewport_coord(9999, max_value=VIEWPORT_WIDTH) == VIEWPORT_WIDTH
    assert clamp_viewport_coord(400.6, max_value=VIEWPORT_HEIGHT) == 401
    assert clamp_viewport_coord("bad", max_value=VIEWPORT_HEIGHT) == 0


def test_admin_remote_login_html_asset_is_registered() -> None:
    asset = load_web_asset("/admin/remote-login")
    assert asset is not None
    raw, ctype = asset
    assert "text/html" in ctype
    html = raw.decode("utf-8")
    assert "/api/hub/remote-login/start" in html
    assert "다미네 밴드1" in html
    assert "나인티 번장" in html
