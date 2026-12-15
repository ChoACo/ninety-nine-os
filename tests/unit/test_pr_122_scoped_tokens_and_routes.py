"""PR-122 (Step 1): Multi-token RBAC, store scopes, and /admin & /pickup routes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from nnos.hub.api_server import HubApiServer
from nnos.hub.auth_tokens import (
    ROLE_ADMIN,
    ROLE_PICKUP,
    STORE_SCOPE_ALL,
    HubTokenRegistry,
)
from nnos.hub.event_bus import HubEventBus
from nnos.hub.web import load_web_asset


class _StubDaemon:
    def __init__(self, store_ids: tuple[str, ...] = ("ninety_nine", "damine")) -> None:
        self.store_ids = list(store_ids)
        self.event_bus = HubEventBus()

    def publish_event(self, event_type: str, store_id: str, payload: dict[str, Any]) -> None:
        self.event_bus.publish(event_type, store_id, payload)

    def health_snapshot(self) -> dict[str, Any]:
        return {"ok": True, "stores": list(self.store_ids)}

    def get_hub_diagnostics(self) -> dict[str, Any]:
        return {"ok": True, "stores": list(self.store_ids)}

    def get_pickup_sold(
        self, store_id: str, *, channel: str = "band", period: str = "7d"
    ) -> dict[str, Any]:
        if store_id not in self.store_ids:
            raise KeyError(store_id)
        return {"store_id": store_id, "channel": channel, "period": period, "items": []}

    def toggle_pickup_mark(
        self,
        store_id: str,
        *,
        channel_code: str,
        item_key: str,
        picked_up: bool,
    ) -> dict[str, Any]:
        if store_id not in self.store_ids:
            raise KeyError(store_id)
        return {
            "ok": True,
            "store_id": store_id,
            "channel_code": channel_code,
            "item_key": item_key,
            "picked_up": picked_up,
        }

    def get_band_overview(self, store_id: str, *, limit: int = 40) -> dict[str, Any]:
        return {"store_id": store_id, "limit": limit, "items": []}

    def run_daily_sqlite_backup(self, *, force: bool = False) -> dict[str, Any]:
        return {"ok": True, "force": force}


def _http_json(
    url: str,
    *,
    token: str = "",
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return exc.code, parsed


def test_registry_persistence_rotation_revocation_and_event_filter(tmp_path: Path) -> None:
    store_file = tmp_path / "hub_tokens.json"
    reg = HubTokenRegistry(master_token="master_secret_token_123456", storage_path=store_file)

    master = reg.authenticate("master_secret_token_123456")
    assert master is not None
    assert master.is_admin is True
    assert master.entry_path == "/admin"

    damine_rec = reg.create_token(
        label="다미네 매장 픽업",
        role=ROLE_PICKUP,
        store_scope="damine",
        valid_stores=("ninety_nine", "damine"),
    )
    assert damine_rec["role"] == ROLE_PICKUP
    assert damine_rec["store_scope"] == "damine"
    assert damine_rec["allowed_stores"] == ["damine"]
    assert damine_rec["entry_path"] == "/pickup"
    assert damine_rec["pairing_path"].startswith("/pickup?token=")

    # Reload from disk
    reloaded = HubTokenRegistry(master_token="master_secret_token_123456", storage_path=store_file)
    p = reloaded.authenticate(damine_rec["token"])
    assert p is not None
    assert p.is_admin is False
    assert p.can_access_store("damine") is True
    assert p.can_access_store("ninety_nine") is False
    assert p.filter_stores(["ninety_nine", "damine"]) == ["damine"]
    assert p.can_receive_event("pickup_updated", "damine") is True
    assert p.can_receive_event("pickup_updated", "ninety_nine") is False
    assert p.can_receive_event("token_rotated", "hub") is False
    assert p.can_receive_event("hub_token_created", "hub") is False

    # Rotate sub-token
    rotated = reloaded.rotate_sub_token(damine_rec["token_id"])
    assert rotated["token"] != damine_rec["token"]
    assert reloaded.authenticate(damine_rec["token"]) is None
    assert reloaded.authenticate(rotated["token"]) is not None

    # Revoke sub-token
    revoked = reloaded.revoke_token(damine_rec["token_id"])
    assert revoked["active"] is False
    assert reloaded.authenticate(rotated["token"]) is None

    with pytest.raises(ValueError):
        reloaded.revoke_token("master")
    with pytest.raises(ValueError):
        reloaded.create_token(
            label="bad",
            role=ROLE_PICKUP,
            store_scope="unknown_store",
            valid_stores=("ninety_nine", "damine"),
        )


def test_web_assets_split_routes_and_manifests() -> None:
    admin_html, admin_ct = load_web_asset("/admin") or (b"", "")
    pickup_html, pickup_ct = load_web_asset("/pickup") or (b"", "")
    assert "text/html" in admin_ct
    assert "text/html" in pickup_ct
    assert b'href="/admin/manifest.json"' in admin_html
    assert b'href="/pickup/manifest.json"' in pickup_html

    admin_mf_raw, _ = load_web_asset("/admin/manifest.json") or (b"{}", "")
    pickup_mf_raw, _ = load_web_asset("/pickup/manifest.json") or (b"{}", "")
    admin_mf = json.loads(admin_mf_raw.decode("utf-8"))
    pickup_mf = json.loads(pickup_mf_raw.decode("utf-8"))
    assert admin_mf["start_url"] == "/admin"
    assert admin_mf["orientation"] == "any"
    assert pickup_mf["start_url"] == "/pickup"
    assert pickup_mf["scope"] == "/pickup"
    assert pickup_mf["orientation"] == "any"


def test_hub_api_server_enforces_token_rbac_and_store_scopes(tmp_path: Path) -> None:
    master_tok = "admin_master_secret_999999"
    registry = HubTokenRegistry(
        master_token=master_tok,
        storage_path=tmp_path / "hub_tokens.json",
    )
    daemon = _StubDaemon(("ninety_nine", "damine"))
    server = HubApiServer(
        daemon,  # type: ignore[arg-type]
        host="127.0.0.1",
        port=0,
        api_token=master_tok,
        token_registry=registry,
    )
    host, port = server.start()
    base = f"http://{host}:{port}"
    try:
        # 1. Admin whoami
        code, whoami = _http_json(f"{base}/api/auth/whoami", token=master_tok)
        assert code == 200
        assert whoami["role"] == ROLE_ADMIN
        assert whoami["is_admin"] is True
        assert whoami["allowed_stores"] == ["ninety_nine", "damine"]

        # 2. Admin creates 3 pickup tokens: all, ninety_nine, damine
        code, c_all = _http_json(
            f"{base}/api/hub/tokens",
            token=master_tok,
            method="POST",
            body={"label": "전체 픽업", "role": "pickup", "store_scope": STORE_SCOPE_ALL},
        )
        assert code == 200
        tok_all = c_all["item"]["token"]

        code, c_99 = _http_json(
            f"{base}/api/hub/tokens",
            token=master_tok,
            method="POST",
            body={"label": "나인티 픽업", "role": "pickup", "store_scope": "ninety_nine"},
        )
        assert code == 200
        tok_99 = c_99["item"]["token"]

        code, c_dm = _http_json(
            f"{base}/api/hub/tokens",
            token=master_tok,
            method="POST",
            body={"label": "다미네 픽업", "role": "pickup", "store_scope": "damine"},
        )
        assert code == 200
        tok_dm = c_dm["item"]["token"]
        dm_id = c_dm["item"]["token_id"]

        # 3. Admin lists tokens (for QR display in Admin Web/App)
        code, listed = _http_json(f"{base}/api/hub/tokens", token=master_tok)
        assert code == 200
        assert listed["master"]["token"] == master_tok
        assert len(listed["tokens"]) == 3

        # 4. Damine-only pickup token checks
        code, who_dm = _http_json(f"{base}/api/auth/whoami", token=tok_dm)
        assert code == 200
        assert who_dm["role"] == ROLE_PICKUP
        assert who_dm["store_scope"] == "damine"
        assert who_dm["allowed_stores"] == ["damine"]
        assert who_dm["entry_path"] == "/pickup"

        code, stores_dm = _http_json(f"{base}/api/stores", token=tok_dm)
        assert code == 200
        assert stores_dm["stores"] == ["damine"]

        # Allowed: damine pickup read & toggle
        code, _ = _http_json(f"{base}/api/stores/damine/pickup/sold", token=tok_dm)
        assert code == 200
        code, _ = _http_json(
            f"{base}/api/stores/damine/pickup/toggle",
            token=tok_dm,
            method="POST",
            body={"channel_code": "band", "item_key": "k1", "picked_up": True},
        )
        assert code == 200

        # Blocked (403): ninety_nine pickup read & toggle
        code, _ = _http_json(f"{base}/api/stores/ninety_nine/pickup/sold", token=tok_dm)
        assert code == 403
        code, _ = _http_json(
            f"{base}/api/stores/ninety_nine/pickup/toggle",
            token=tok_dm,
            method="POST",
            body={"channel_code": "band", "item_key": "k1", "picked_up": True},
        )
        assert code == 403

        # Blocked (403): admin/band/hub endpoints
        for blocked_url in (
            f"{base}/api/hub/tokens",
            f"{base}/api/hub/diagnostics",
            f"{base}/api/stores/damine/band/overview",
        ):
            code, _ = _http_json(blocked_url, token=tok_dm)
            assert code == 403, f"Expected 403 on {blocked_url}, got {code}"

        code, _ = _http_json(
            f"{base}/api/hub/backup/run",
            token=tok_dm,
            method="POST",
            body={},
        )
        assert code == 403

        # 5. Ninety-nine-only & All-store pickup tokens
        code, stores_99 = _http_json(f"{base}/api/stores", token=tok_99)
        assert code == 200
        assert stores_99["stores"] == ["ninety_nine"]

        code, stores_all = _http_json(f"{base}/api/stores", token=tok_all)
        assert code == 200
        assert stores_all["stores"] == ["ninety_nine", "damine"]
        code, _ = _http_json(f"{base}/api/stores/ninety_nine/pickup/sold", token=tok_all)
        assert code == 200
        code, _ = _http_json(f"{base}/api/stores/damine/pickup/sold", token=tok_all)
        assert code == 200
        code, _ = _http_json(f"{base}/api/hub/diagnostics", token=tok_all)
        assert code == 403

        # 6. Admin revokes damine token -> immediate 401
        code, rev = _http_json(
            f"{base}/api/hub/tokens/{dm_id}/revoke",
            token=master_tok,
            method="POST",
            body={},
        )
        assert code == 200
        assert rev["item"]["active"] is False

        code, _ = _http_json(f"{base}/api/stores/damine/pickup/sold", token=tok_dm)
        assert code == 401
    finally:
        server.stop()
