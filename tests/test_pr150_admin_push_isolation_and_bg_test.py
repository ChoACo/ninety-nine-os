"""PR-150 tests: admin push isolation, admin-only custom target, and 5s background test."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from nnos.hub.auth_tokens import ROLE_ADMIN, ROLE_PICKUP, AuthPrincipal
from nnos.hub.web_push import HubWebPushManager

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_principal(token_id: str, role: str, label: str) -> AuthPrincipal:
    return AuthPrincipal(
        token_id=token_id,
        label=label,
        role=role,
        store_scope="all",
        allowed_stores=("ninety_nine", "damine"),
    )


def test_admin_subscription_isolation_and_admin_self_custom_push(tmp_path: Path) -> None:
    mgr = HubWebPushManager(data_dir=tmp_path)
    admin = _make_principal("admin_master", ROLE_ADMIN, "관리자")
    pickup = _make_principal("tok_pickup_1", ROLE_PICKUP, "준혁이")

    mgr.subscribe(
        admin,
        {
            "endpoint": "https://fcm.googleapis.com/fcm/send/admin_dev_1",
            "keys": {"p256dh": "a", "auth": "b"},
        },
        device_label="Admin Phone",
    )
    mgr.subscribe(
        pickup,
        {
            "endpoint": "https://fcm.googleapis.com/fcm/send/pickup_dev_1",
            "keys": {"p256dh": "c", "auth": "d"},
        },
        device_label="Pickup Phone",
    )

    # Admin modal sees ONLY admin's own devices by default
    admin_list = mgr.list_subscriptions(admin)
    assert admin_list["count"] == 1
    assert admin_list["items"][0]["token_id"] == "admin_master"
    assert mgr.list_subscriptions(admin, include_all=True)["count"] == 2

    # Custom push to admin_self delivers ONLY to admin device, not pickup
    with patch.object(mgr, "_send_to_targets_detailed", return_value=(1, [], 0)) as mock_send:
        res = mgr.send_custom_push(
            "admin_self",
            title="관리자 테스트",
            body="관리자 전용 알림",
            caller_token_id=admin.token_id,
        )
        assert res["ok"] is True
        assert res["total"] == 1
        targets, payload = mock_send.call_args[0]
        assert len(targets) == 1
        assert targets[0]["token_id"] == "admin_master"
        assert payload["url"] == "/admin"

    # Delayed 5-second background test schedules immediately without blocking
    delayed = mgr.send_test_push(admin, delay_seconds=5)
    assert delayed["ok"] is True
    assert delayed["scheduled"] is True
    assert delayed["delay_seconds"] == 5
    assert delayed["total"] == 1


def test_pr150_frontend_pure_os_push_and_admin_target_option() -> None:
    pwa_js = (REPO_ROOT / "src/nnos/hub/web/shared/pwa.js").read_text(encoding="utf-8")
    assert "showHeadsUpBanner" not in pwa_js
    assert 'id="pushTestDelayBtn"' in pwa_js
    assert "delay_seconds: delaySeconds" in pwa_js

    sw_js = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert "nnos-shell-v4-" in sw_js
    assert "nnos_push_received" not in sw_js
    assert "nnos_push_history_sync" in sw_js

    admin_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert '<option value="admin_self">관리자 토큰 (내 기기만 테스트)</option>' in admin_js
