"""PR-152 tests: direct web APK download route and admin APK upload endpoint."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_pr152_apk_routes_and_frontend_download_button() -> None:
    api_py = (REPO_ROOT / "src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    assert 'if path == "/download/99-os.apk":' in api_py
    assert 'if path == "/download/99-os.apk/status":' in api_py
    assert 'if path == "/api/hub/upload-apk":' in api_py
    assert "application/vnd.android.package-archive" in api_py
    assert r'raw_apk[:4] != b"PK\x03\x04"' in api_py

    pwa_js = (REPO_ROOT / "src/nnos/hub/web/shared/pwa.js").read_text(encoding="utf-8")
    assert "/download/99-os.apk/status" in pwa_js
    assert 'href="/download/99-os.apk"' in pwa_js
