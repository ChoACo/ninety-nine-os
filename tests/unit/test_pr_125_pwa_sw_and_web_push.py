"""PR-125 (Step 4): Service Worker, PNG/maskable icons, VAPID Web Push & per-token notifications."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from nnos.hub.api_server import HubApiServer
from nnos.hub.auth_tokens import ROLE_ADMIN, ROLE_PICKUP, AuthPrincipal, HubTokenRegistry
from nnos.hub.event_bus import HubEvent, HubEventBus
from nnos.hub.web import load_web_asset
from nnos.hub.web_push import (
    HubWebPushManager,
    is_in_quiet_hours,
    map_hub_event_to_push,
)

KST = timezone(timedelta(hours=9))


class _StubDaemon:
    def __init__(self) -> None:
        self.store_ids = ["ninety_nine", "damine"]
        self.event_bus = HubEventBus()

    def publish_event(self, event_type: str, store_id: str, payload: dict[str, Any]) -> None:
        self.event_bus.publish(event_type, store_id, payload)

    def health_snapshot(self) -> dict[str, Any]:
        return {"ok": True}


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"raw": body}


def test_sw_pwa_and_icon_assets_and_manifests() -> None:
    sw = load_web_asset("/sw.js")
    assert sw is not None
    assert "application/javascript" in sw[1]
    assert b"notificationclick" in sw[0]
    assert b"push" in sw[0]

    pwa_js = load_web_asset("/shared/pwa.js")
    assert pwa_js is not None
    assert "application/javascript" in pwa_js[1]
    assert b"beforeinstallprompt" in pwa_js[0]

    for icon_path in (
        "/icons/admin-192.png",
        "/icons/admin-512.png",
        "/icons/admin-maskable-512.png",
        "/icons/pickup-192.png",
        "/icons/pickup-512.png",
        "/icons/pickup-maskable-512.png",
    ):
        asset = load_web_asset(icon_path)
        assert asset is not None, f"missing {icon_path}"
        assert asset[1] == "image/png"
        assert asset[0].startswith(b"\x89PNG\r\n\x1a\n")

    admin_manifest = json.loads((load_web_asset("/admin/manifest.json") or (b"{}", ""))[0])
    pickup_manifest = json.loads((load_web_asset("/pickup/manifest.json") or (b"{}", ""))[0])
    assert any("admin-maskable-512.png" in i["src"] for i in admin_manifest["icons"])
    assert any("pickup-maskable-512.png" in i["src"] for i in pickup_manifest["icons"])

    admin_html = (load_web_asset("/admin") or (b"", ""))[0].decode("utf-8")
    pickup_html = (load_web_asset("/pickup") or (b"", ""))[0].decode("utf-8")
    assert 'id="notifOpenBtn"' in admin_html
    assert 'id="notifOpenBtn"' in pickup_html
    assert "apple-touch-icon" in admin_html
    assert "apple-touch-icon" in pickup_html


def test_web_push_vapid_quiet_hours_and_store_scope_isolation(tmp_path: Path) -> None:
    mgr = HubWebPushManager(data_dir=tmp_path)
    if mgr.is_available:
        assert (tmp_path / "hub_vapid.json").is_file()
        mgr2 = HubWebPushManager(data_dir=tmp_path)
        assert mgr2.vapid_public_key == mgr.vapid_public_key

    prefs = {
        "quiet_hours_enabled": True,
        "quiet_start": "23:00",
        "quiet_end": "08:00",
    }
    assert is_in_quiet_hours(prefs, now_kst=datetime(2026, 4, 20, 23, 30, tzinfo=KST)) is True
    assert is_in_quiet_hours(prefs, now_kst=datetime(2026, 4, 21, 7, 59, tzinfo=KST)) is True
    assert is_in_quiet_hours(prefs, now_kst=datetime(2026, 4, 21, 8, 0, tzinfo=KST)) is False
    assert is_in_quiet_hours(prefs, now_kst=datetime(2026, 4, 21, 14, 0, tzinfo=KST)) is False

    admin_p = AuthPrincipal(
        token_id="master",
        label="마스터",
        role=ROLE_ADMIN,
        store_scope="all",
        allowed_stores=("ninety_nine", "damine"),
    )
    damine_p = AuthPrincipal(
        token_id="tok_damine",
        label="다미네 픽업",
        role=ROLE_PICKUP,
        store_scope="damine",
        allowed_stores=("damine",),
    )

    mgr.subscribe(
        admin_p,
        {"endpoint": "https://push.example/admin", "keys": {"p256dh": "k1", "auth": "a1"}},
    )
    mgr.subscribe(
        damine_p,
        {"endpoint": "https://push.example/damine", "keys": {"p256dh": "k2", "auth": "a2"}},
    )
    mgr.update_preferences(
        admin_p,
        {
            "quiet_hours_enabled": True,
            "quiet_start": "23:00",
            "quiet_end": "08:00",
            "quiet_allow_urgent": True,
        },
    )

    ev_damine_sale = HubEvent(
        event_type="sale_confirmed",
        store_id="damine",
        payload={"title": "다미네 니트"},
    )
    ev_nn_sale = HubEvent(
        event_type="sale_confirmed",
        store_id="ninety_nine",
        payload={"title": "나인티 자켓"},
    )
    ev_band_alert = HubEvent(
        event_type="band_session_alert",
        store_id="damine",
        payload={"message": "세션 만료"},
    )

    spec_damine = map_hub_event_to_push(ev_damine_sale)
    spec_nn = map_hub_event_to_push(ev_nn_sale)
    spec_alert = map_hub_event_to_push(ev_band_alert)
    assert spec_damine is not None and spec_nn is not None and spec_alert is not None
    assert map_hub_event_to_push(
        HubEvent(event_type="unknown_event", store_id="damine", payload={})
    ) is None

    damine_sub = mgr._subscriptions["https://push.example/damine"]
    admin_sub = mgr._subscriptions["https://push.example/admin"]
    daytime = datetime(2026, 4, 20, 14, 0, tzinfo=KST)
    nighttime = datetime(2026, 4, 20, 23, 30, tzinfo=KST)

    # Store & role isolation for damine pickup token
    assert mgr.should_deliver(damine_sub, spec_damine, now_kst=daytime) is True
    assert mgr.should_deliver(damine_sub, spec_nn, now_kst=daytime) is False
    assert mgr.should_deliver(damine_sub, spec_alert, now_kst=daytime) is False

    # Quiet hours + urgent bypass for admin token
    assert mgr.should_deliver(admin_sub, spec_damine, now_kst=daytime) is True
    assert mgr.should_deliver(admin_sub, spec_damine, now_kst=nighttime) is False
    assert mgr.should_deliver(admin_sub, spec_alert, now_kst=nighttime) is True


def test_live_push_http_endpoints_for_admin_and_pickup(tmp_path: Path) -> None:
    master_tok = "admin_push_master_secret_5678"
    reg = HubTokenRegistry(master_token=master_tok, storage_path=tmp_path / "tokens.json")
    sub = reg.create_token(
        label="나인티 픽업",
        role=ROLE_PICKUP,
        store_scope="ninety_nine",
        valid_stores=("ninety_nine", "damine"),
    )
    push_mgr = HubWebPushManager(data_dir=tmp_path)
    server = HubApiServer(
        _StubDaemon(),  # type: ignore[arg-type]
        host="127.0.0.1",
        port=0,
        api_token=master_tok,
        token_registry=reg,
        push_manager=push_mgr,
    )
    host, port = server.start()
    base = f"http://{host}:{port}"
    try:
        # Unauthenticated rejected
        code, _ = _http_json(f"{base}/api/push/preferences")
        assert code == 401

        # Both admin and pickup can fetch VAPID key and isolated preferences
        for tok, expected_cats in ((master_tok, 5), (sub["token"], 1)):
            code, key_data = _http_json(f"{base}/api/push/vapid-public-key", token=tok)
            assert code == 200
            assert "available" in key_data

            code, pref_data = _http_json(f"{base}/api/push/preferences", token=tok)
            assert code == 200
            assert len(pref_data["categories_meta"]) == expected_cats

        # Pickup updates its own preferences without touching admin
        code, updated = _http_json(
            f"{base}/api/push/preferences",
            method="POST",
            token=sub["token"],
            payload={"quiet_hours_enabled": True, "quiet_start": "22:00", "quiet_end": "09:00"},
        )
        assert code == 200
        assert updated["preferences"]["quiet_hours_enabled"] is True
        assert updated["preferences"]["quiet_start"] == "22:00"

        _, admin_prefs = _http_json(f"{base}/api/push/preferences", token=master_tok)
        assert admin_prefs["preferences"]["quiet_hours_enabled"] is False

        # Subscribe & unsubscribe lifecycle for pickup token
        ep = "https://push.example/pickup-device-1"
        code, sub_res = _http_json(
            f"{base}/api/push/subscribe",
            method="POST",
            token=sub["token"],
            payload={"subscription": {"endpoint": ep, "keys": {"p256dh": "pub1", "auth": "sec1"}}},
        )
        assert code == 200 and sub_res["ok"] is True

        code, test_res = _http_json(
            f"{base}/api/push/test", method="POST", token=sub["token"], payload={}
        )
        assert code == 200
        assert "sent" in test_res

        code, unsub_res = _http_json(
            f"{base}/api/push/unsubscribe",
            method="POST",
            token=sub["token"],
            payload={"endpoint": ep},
        )
        assert code == 200 and unsub_res["removed"] is True
    finally:
        server.stop()
