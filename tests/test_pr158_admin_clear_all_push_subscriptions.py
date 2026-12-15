"""PR-158: Admin-only one-click reset to clear all push subscriptions across all tokens/devices."""

from pathlib import Path

import pytest

from nnos.hub.auth_tokens import ROLE_ADMIN, ROLE_PICKUP, AuthPrincipal
from nnos.hub.web_push import HubWebPushManager

ROOT = Path(__file__).resolve().parents[1]
PWA_JS = ROOT / "src" / "nnos" / "hub" / "web" / "shared" / "pwa.js"
API_PY = ROOT / "src" / "nnos" / "hub" / "api_server.py"
SW_JS = ROOT / "src" / "nnos" / "hub" / "web" / "sw.js"


def _admin() -> AuthPrincipal:
    return AuthPrincipal(
        token_id="tok_admin",
        role=ROLE_ADMIN,
        label="Admin",
        store_scope="all",
        allowed_stores=("99", "damine"),
    )


def _pickup() -> AuthPrincipal:
    return AuthPrincipal(
        token_id="tok_pickup_1",
        role=ROLE_PICKUP,
        label="Pickup",
        store_scope="99",
        allowed_stores=("99",),
    )


def test_pr158_clear_all_subscriptions_requires_admin_and_clears_all(tmp_path: Path) -> None:
    mgr = HubWebPushManager(data_dir=tmp_path)
    admin = _admin()
    pickup = _pickup()

    mgr.subscribe(
        pickup,
        {
            "endpoint": "https://fcm.googleapis.com/fcm/send/legacy-chrome-1",
            "keys": {"p256dh": "k1", "auth": "a1"},
        },
        device_label="Android Chrome",
    )
    mgr.subscribe(
        admin,
        {
            "endpoint": "https://fcm.googleapis.com/fcm/send/legacy-chrome-2",
            "keys": {"p256dh": "k2", "auth": "a2"},
        },
        device_label="Android Chrome",
    )
    mgr.subscribe_native(
        pickup,
        fcm_token="native-fcm-token-1234567890",
        device_label="Android 99 앱",
    )

    # Pickup token cannot clear all subscriptions
    with pytest.raises(PermissionError):
        mgr.clear_all_subscriptions(pickup)

    # Admin web_only=True removes only web subscriptions and preserves native fcm://
    res_web = mgr.clear_all_subscriptions(admin, web_only=True)
    assert res_web["ok"] is True
    assert res_web["removed"] == 2
    assert res_web["remaining"] == 1
    assert res_web["web_only"] is True

    # Admin full clear removes everything including native fcm://
    res_all = mgr.clear_all_subscriptions(admin, web_only=False)
    assert res_all["ok"] is True
    assert res_all["removed"] == 1
    assert res_all["remaining"] == 0
    assert mgr.list_subscriptions(admin, include_all=True)["count"] == 0


def test_pr158_api_route_and_admin_ui_button_present() -> None:
    api_text = API_PY.read_text(encoding="utf-8")
    assert 'if path == "/api/push/subscriptions/clear-all":' in api_text
    assert "clear_all_subscriptions(" in api_text

    pwa_text = PWA_JS.read_text(encoding="utf-8")
    assert 'id="pushClearAllBtn"' in pwa_text
    assert 'surface === "admin"' in pwa_text
    assert '"/api/push/subscriptions/clear-all"' in pwa_text

    sw_text = SW_JS.read_text(encoding="utf-8")
    assert 'SHELL_CACHE = "nnos-shell-v4-y"' in sw_text
