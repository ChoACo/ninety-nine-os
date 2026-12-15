"""PR-147 tests: multi-device same-token push, monochrome 99 badge & WebAPK manifests."""

from __future__ import annotations

import json
from pathlib import Path

from nnos.hub.web import load_web_asset

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_monochrome_badge_asset_and_webapk_manifests() -> None:
    badge = load_web_asset("/icons/badge-96.png")
    assert badge is not None
    raw, mime = badge
    assert mime == "image/png"
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"

    for rel, expected_id in (
        ("src/nnos/hub/web/manifest_pickup.json", "/pickup"),
        ("src/nnos/hub/web/manifest_admin.json", "/admin"),
    ):
        mf = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))
        assert mf["id"] == expected_id
        assert mf["display"] == "standalone"


def test_sw_uses_monochrome_badge_and_pwa_checks_local_subscription() -> None:
    sw_js = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert '"/icons/badge-96.png"' in sw_js
    assert 'const badge = payload.badge || "/icons/badge-96.png";' in sw_js
    assert "const uniqueTag = payload.tag || `nnos-${Date.now()}`;" in sw_js
    assert "requireInteraction: Boolean(payload.urgent)" in sw_js
    assert "v4-q" in sw_js

    pwa_js = (REPO_ROOT / "src/nnos/hub/web/shared/pwa.js").read_text(encoding="utf-8")
    assert "async function getLocalSubscriptionSafe()" in pwa_js
    assert "이 기기 꺼짐 (다른 기기 ${subCount}대)" in pwa_js
    assert "id=\"pushInlineHint\"" in pwa_js
    assert "현재 기기" in pwa_js
