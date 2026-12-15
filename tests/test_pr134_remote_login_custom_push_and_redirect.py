"""Tests for PR-134 (Band Remote Login OTP/QR, Custom Pickup Push & Root Redirect)."""

from __future__ import annotations

from pathlib import Path

import pytest

from nnos.hub.auth_tokens import ROLE_ADMIN, ROLE_PICKUP, AuthPrincipal
from nnos.hub.band_remote_login import (
    _is_band_logged_in_url,
    _naver_login_url,
    _sanitize_otp,
)
from nnos.hub.web import load_web_asset
from nnos.hub.web_push import HubWebPushManager

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_band_remote_login_helpers() -> None:
    assert "mode=number" in _naver_login_url("otp")
    assert "mode=qrcode" in _naver_login_url("qr")
    assert _is_band_logged_in_url("https://band.us/feed") is True
    assert _is_band_logged_in_url("https://band.us/band/12345") is True
    assert _is_band_logged_in_url("https://auth.band.us/login_page") is False
    assert _is_band_logged_in_url("https://nid.naver.com/nidlogin.login") is False
    assert _sanitize_otp("1234-5678") == "12345678"
    with pytest.raises(ValueError):
        _sanitize_otp("1234")


def test_custom_push_targets_specific_pickup_token_and_scopes_history(tmp_path: Path) -> None:
    mgr = HubWebPushManager(data_dir=tmp_path)
    tok_a = AuthPrincipal(
        token_id="tok-a",
        label="매장폰 A",
        role=ROLE_PICKUP,
        store_scope="all",
        allowed_stores=("ninety_nine", "damine"),
    )
    tok_b = AuthPrincipal(
        token_id="tok-b",
        label="매장폰 B",
        role=ROLE_PICKUP,
        store_scope="all",
        allowed_stores=("ninety_nine", "damine"),
    )
    admin = AuthPrincipal(
        token_id="master",
        label="마스터",
        role=ROLE_ADMIN,
        store_scope="all",
        allowed_stores=("ninety_nine", "damine"),
    )

    res = mgr.send_custom_push(
        "tok-a",
        title="긴급 안내",
        body="랄프로렌 니트 택배 보류해 주세요.",
    )
    assert res["ok"] is True
    assert res["target_token_id"] == "tok-a"
    assert res["history_id"]

    # tok-a and admin see it; tok-b does NOT see a message targeted strictly to tok-a.
    assert mgr.list_history(tok_a)["total"] == 1
    assert mgr.list_history(admin)["total"] == 1
    assert mgr.list_history(tok_b)["total"] == 0

    # Broadcast to all_pickup is visible to both tok-a and tok-b.
    res_all = mgr.send_custom_push(
        "all_pickup",
        title="공지",
        body="오늘 6시 택배 마감입니다.",
    )
    assert res_all["ok"] is True
    assert mgr.list_history(tok_a)["total"] == 2
    assert mgr.list_history(tok_b)["total"] == 1


def test_legacy_route_preserved_and_root_redirects_to_admin() -> None:
    # Legacy index.html asset remains intact via /legacy and /index.html (and load_web_asset("/"))
    assert load_web_asset("/legacy") is not None
    assert load_web_asset("/index.html") is not None
    assert load_web_asset("/") is not None

    api_src = (REPO_ROOT / "src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    assert 'if path == "/":' in api_src
    assert 'target = f"/admin?{parsed.query}" if parsed.query else "/admin"' in api_src
    assert 'if path == "/api/push/send-custom":' in api_src

    admin_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert "function openBandRemoteLoginSheet(" in admin_js
    assert 'id="customPushForm"' in admin_js
    assert "/api/push/send-custom" in admin_js

    pickup_js = (REPO_ROOT / "src/nnos/hub/web/pickup/app.js").read_text(encoding="utf-8")
    assert 'evt === "custom_alert"' in pickup_js

    sw_src = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert 'const SHELL_CACHE = "nnos-shell-v4-i";' in sw_src
