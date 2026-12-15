"""PR-155 tests: APK-only gate, Main/Server PC IP allowlist, and QR-only app login."""

from __future__ import annotations

from pathlib import Path

from nnos.hub.api_server import is_private_or_loopback_ip
from nnos.hub.web import load_web_asset

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_pr155_private_ip_and_access_gate_endpoints() -> None:
    assert is_private_or_loopback_ip("127.0.0.1") is True
    assert is_private_or_loopback_ip("::1") is True
    assert is_private_or_loopback_ip("192.168.0.15") is True
    assert is_private_or_loopback_ip("10.0.0.2") is True
    assert is_private_or_loopback_ip("8.8.8.8") is False
    assert is_private_or_loopback_ip("211.100.50.10") is False

    api_py = (REPO_ROOT / "src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    assert 'if path == "/api/client/access-check":' in api_py
    assert 'if path == "/api/hub/web-ip-allowlist":' in api_py
    assert "CF-Connecting-IP" in api_py

    asset = load_web_asset("/shared/access_gate.js")
    assert asset is not None
    raw, _ = asset
    assert b"enforceApkOrAllowedIpGate" in raw
    assert b"applyApkQrOnlyLoginUi" in raw


def test_pr155_pickup_and_admin_enforce_gate() -> None:
    pickup_js = (REPO_ROOT / "src/nnos/hub/web/pickup/app.js").read_text(encoding="utf-8")
    admin_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert "enforceApkOrAllowedIpGate" in pickup_js
    assert "enforceApkOrAllowedIpGate" in admin_js
