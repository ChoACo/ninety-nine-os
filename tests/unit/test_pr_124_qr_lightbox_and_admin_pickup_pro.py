"""PR-124 (Step 3): Admin QR SVG, Lightbox, and /pickup & /admin Pro UI tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from nnos.hub.api_server import HubApiServer
from nnos.hub.auth_tokens import ROLE_PICKUP, HubTokenRegistry
from nnos.hub.event_bus import HubEventBus
from nnos.hub.web import load_web_asset


class _StubDaemon:
    def __init__(self) -> None:
        self.store_ids = ["ninety_nine", "damine"]
        self.event_bus = HubEventBus()

    def publish_event(self, event_type: str, store_id: str, payload: dict[str, Any]) -> None:
        self.event_bus.publish(event_type, store_id, payload)

    def health_snapshot(self) -> dict[str, Any]:
        return {"ok": True}


def _http_raw(url: str, *, token: str = "") -> tuple[int, str, bytes]:
    req = Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urlopen(req, timeout=5.0) as resp:
            return resp.status, str(resp.headers.get("Content-Type") or ""), resp.read()
    except HTTPError as exc:
        return exc.code, str(exc.headers.get("Content-Type") or ""), exc.read()


def test_lightbox_asset_and_pro_ui_markers() -> None:
    lb_asset = load_web_asset("/shared/lightbox.js")
    assert lb_asset is not None
    assert "application/javascript" in lb_asset[1]
    assert b"pinchStartDist" in lb_asset[0]

    pickup_html = (load_web_asset("/pickup") or (b"", ""))[0].decode("utf-8")
    pickup_js = (load_web_asset("/pickup/app.js") or (b"", ""))[0].decode("utf-8")
    assert 'id="wakeLockBtn"' in pickup_html
    assert 'id="buyerGroupToggle"' in pickup_html
    assert "createLightbox" in pickup_js
    assert "navigator.wakeLock" in pickup_js

    admin_html = (load_web_asset("/admin") or (b"", ""))[0].decode("utf-8")
    admin_js = (load_web_asset("/admin/app.js") or (b"", ""))[0].decode("utf-8")
    assert 'id="qrModal"' in admin_html
    assert "/exceptions/action" in admin_js
    assert "/rotation/publish/start" in admin_js
    assert "/api/hub/logs/tail" in admin_js


def test_qr_endpoint_admin_only_and_revoked_rejected(tmp_path: Path) -> None:
    master_tok = "admin_qr_master_secret_1234"
    reg = HubTokenRegistry(master_token=master_tok, storage_path=tmp_path / "tokens.json")
    sub = reg.create_token(
        label="다미네 픽업",
        role=ROLE_PICKUP,
        store_scope="damine",
        valid_stores=("ninety_nine", "damine"),
    )
    server = HubApiServer(
        _StubDaemon(),  # type: ignore[arg-type]
        host="127.0.0.1",
        port=0,
        api_token=master_tok,
        token_registry=reg,
    )
    host, port = server.start()
    base = f"http://{host}:{port}"
    try:
        # Pickup token cannot access QR endpoint -> 403
        code, _, _ = _http_raw(
            f"{base}/api/hub/tokens/{sub['token_id']}/qr?origin=https://os.ninety-nine-vintage.store",
            token=sub["token"],
        )
        assert code == 403

        # Admin token accesses master & sub QR (200 SVG if qrcode installed, else 501)
        for tid in ("master", sub["token_id"]):
            code, ct, body = _http_raw(
                f"{base}/api/hub/tokens/{tid}/qr?origin=https://os.ninety-nine-vintage.store",
                token=master_tok,
            )
            assert code in (200, 501)
            if code == 200:
                assert "image/svg+xml" in ct
                assert b"<svg" in body
            else:
                assert "qrcode" in json.loads(body.decode("utf-8")).get("error", "")

        # Revoked sub-token returns 400
        reg.revoke_token(sub["token_id"])
        code, _, _ = _http_raw(
            f"{base}/api/hub/tokens/{sub['token_id']}/qr?origin=https://os.ninety-nine-vintage.store",
            token=master_tok,
        )
        assert code == 400
    finally:
        server.stop()
