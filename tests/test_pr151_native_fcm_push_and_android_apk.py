"""PR-151 tests: native Android FCM HTTP v1 push and Capacitor APK workflow."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from nnos.hub.auth_tokens import ROLE_PICKUP, AuthPrincipal
from nnos.hub.web_push import FCM_CHANNEL_ID, HubWebPushManager, _build_fcm_v1_payload

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_fcm_v1_payload_and_native_subscription_lifecycle(tmp_path: Path) -> None:
    payload = _build_fcm_v1_payload(
        "fcm_dev_token_123",
        {
            "title": "매장 픽업 대기",
            "body": "랄프로렌 니트 판매완료",
            "url": "/pickup",
            "tag": "pickup-ninety_nine",
            "category": "pickup_new",
            "urgent": True,
        },
    )
    msg = payload["message"]
    assert msg["token"] == "fcm_dev_token_123"
    assert msg["android"]["priority"] == "HIGH"
    assert msg["android"]["notification"]["channel_id"] == FCM_CHANNEL_ID
    assert msg["android"]["notification"]["notification_priority"] == "PRIORITY_MAX"
    assert msg["android"]["notification"]["visibility"] == "PUBLIC"
    assert msg["android"]["notification"]["icon"] == "ic_stat_nnos"

    mgr = HubWebPushManager(data_dir=tmp_path)
    pickup = AuthPrincipal(
        token_id="tok_mom",
        label="어무이",
        role=ROLE_PICKUP,
        store_scope="all",
        allowed_stores=("ninety_nine", "damine"),
    )
    sub_res = mgr.subscribe_native(
        pickup,
        fcm_token="fcm_dev_token_123",
        platform="android",
        device_label="Android 99 앱",
    )
    assert sub_res["ok"] is True
    assert sub_res["kind"] == "fcm"

    listed = mgr.list_subscriptions(pickup)
    assert listed["count"] == 1
    assert listed["items"][0]["host"] == "FCM 네이티브 앱"

    with patch.object(mgr, "_send_fcm_v1", return_value=(True, 200, "")) as mock_fcm:
        res = mgr.send_test_push(pickup)
        assert res["ok"] is True
        assert res["sent"] == 1
        assert mock_fcm.call_count == 1

    with patch.object(mgr, "_send_fcm_v1", return_value=(False, 404, "UNREGISTERED")):
        res2 = mgr.send_test_push(pickup)
        assert res2["ok"] is False
        assert res2["stale_removed"] == 1
    assert mgr.list_subscriptions(pickup)["count"] == 0


def test_pr151_capacitor_config_bridge_and_workflow() -> None:
    cfg = json.loads((REPO_ROOT / "mobile/android-app/capacitor.config.json").read_text("utf-8"))
    assert cfg["appId"] == "store.ninetynine.os"
    assert "os.ninety-nine-vintage.store" in cfg["server"]["url"]

    pwa_js = (REPO_ROOT / "src/nnos/hub/web/shared/pwa.js").read_text("utf-8")
    assert "/api/push/subscribe-native" in pwa_js
    assert "nnos_urgent_popup" in pwa_js
    assert "isCapacitorNative" in pwa_js

    wf = (REPO_ROOT / ".github/workflows/build-android-apk.yml").read_text("utf-8")
    assert "GOOGLE_SERVICES_JSON_B64" in wf
    assert "./gradlew assembleDebug" in wf
