"""Tests for PR-133 (Phase D: Notification History, Device Push & Hub Health)."""

from __future__ import annotations

from pathlib import Path

from nnos.hub.auth_tokens import ROLE_ADMIN, ROLE_PICKUP, AuthPrincipal
from nnos.hub.event_bus import HubEvent
from nnos.hub.web_push import HubWebPushManager

REPO_ROOT = Path(__file__).resolve().parents[1]


def _admin_principal() -> AuthPrincipal:
    return AuthPrincipal(
        token_id="master",
        label="마스터",
        role=ROLE_ADMIN,
        store_scope="all",
        allowed_stores=("ninety_nine", "damine"),
    )


def _pickup_principal(store_scope: str = "damine") -> AuthPrincipal:
    allowed = ("ninety_nine", "damine") if store_scope == "all" else (store_scope,)
    return AuthPrincipal(
        token_id=f"tok-{store_scope}",
        label=f"픽업-{store_scope}",
        role=ROLE_PICKUP,
        store_scope=store_scope,
        allowed_stores=allowed,
    )


def test_notification_history_persists_filters_by_role_and_tracks_read(tmp_path: Path) -> None:
    mgr = HubWebPushManager(data_dir=tmp_path)
    admin = _admin_principal()
    pickup_damine = _pickup_principal("damine")
    pickup_99 = _pickup_principal("ninety_nine")

    # Even with zero subscriptions, events are recorded in persistent history.
    mgr.dispatch_event(
        HubEvent(
            event_type="band_sold_detected",
            store_id="damine",
            payload={"title": "랄프로렌 니트", "price_krw": 25000},
        )
    )
    mgr.dispatch_event(
        HubEvent(
            event_type="hub_backup_completed",
            store_id="ninety_nine",
            payload={"message": "일일 백업 완료"},
        )
    )

    # Reload from disk to verify persistence across restarts.
    mgr2 = HubWebPushManager(data_dir=tmp_path)
    admin_hist = mgr2.list_history(admin)
    assert admin_hist["total"] == 2
    assert admin_hist["unread_count"] == 2

    damine_hist = mgr2.list_history(pickup_damine)
    assert damine_hist["total"] == 1
    assert damine_hist["unread_count"] == 1

    nn_hist = mgr2.list_history(pickup_99)
    assert nn_hist["total"] == 0

    # Mark read for admin only; pickup_damine stays unread.
    res = mgr2.mark_history_read(admin)
    assert res["ok"] is True
    assert res["marked"] == 2
    assert mgr2.list_history(admin)["unread_count"] == 0
    assert mgr2.list_history(pickup_damine)["unread_count"] == 1


def test_per_device_push_subscription_list_and_remove(tmp_path: Path) -> None:
    mgr = HubWebPushManager(data_dir=tmp_path)
    admin = _admin_principal()
    pickup = _pickup_principal("all")

    sub_a = mgr.subscribe(
        admin,
        {
            "endpoint": "https://fcm.googleapis.com/fcm/send/dev-a",
            "keys": {"p256dh": "pubA", "auth": "authA"},
        },
        device_label="Android Chrome",
    )
    sub_b = mgr.subscribe(
        pickup,
        {
            "endpoint": "https://web.push.apple.com/dev-b",
            "keys": {"p256dh": "pubB", "auth": "authB"},
        },
        device_label="iOS Safari",
    )

    # Pickup user sees only their own device; secrets are never exposed.
    pickup_list = mgr.list_subscriptions(pickup)
    assert pickup_list["count"] == 1
    item = pickup_list["items"][0]
    assert item["device_label"] == "iOS Safari"
    assert item["host"] == "web.push.apple.com"
    assert "keys" not in item
    assert "p256dh" not in item

    # Pickup cannot remove admin's device.
    denied = mgr.remove_subscription_by_id(pickup, sub_a["endpoint_id"])
    assert denied["removed"] is False
    assert mgr.total_subscription_count == 2

    # Admin can see both and remove pickup's device.
    assert mgr.list_subscriptions(admin)["count"] == 1
    assert mgr.list_subscriptions(admin, include_all=True)["count"] == 2
    removed = mgr.remove_subscription_by_id(admin, sub_b["endpoint_id"])
    assert removed["removed"] is True
    assert mgr.total_subscription_count == 1


def test_phase_d_frontend_assets_wired() -> None:
    sw_src = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert 'const SHELL_CACHE = "nnos-shell-v4-' in sw_src

    pwa_js = (REPO_ROOT / "src/nnos/hub/web/shared/pwa.js").read_text(encoding="utf-8")
    assert "/api/push/history?limit=30" in pwa_js
    assert "/api/push/history/read" in pwa_js
    assert "/api/push/subscriptions" in pwa_js
    assert "/api/push/subscriptions/remove" in pwa_js
    assert "notifMarkAllReadBtn" in pwa_js

    admin_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert "24시간 허브 헬스 대시보드" in admin_js
    assert "diag.store_health" in admin_js
    assert "diag.backup_mirror_exists" in admin_js
