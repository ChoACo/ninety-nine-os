"""PR-156 tests: stealth 404 Not Found page for non-APK / non-allowlisted web clients."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_pr156_stealth_404_without_download_hint() -> None:
    gate_js = (REPO_ROOT / "src/nnos/hub/web/shared/access_gate.js").read_text(encoding="utf-8")
    assert "404 Not Found" in gate_js
    assert "/download/99-os.apk" not in gate_js
    assert "전용 앱에서만" not in gate_js

    api_py = (REPO_ROOT / "src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    idx = api_py.index('if path == "/api/client/access-check":')
    snippet = api_py[idx : idx + 650]
    assert '"web_allowed": allowed' in snippet
    assert "apk_download_url" not in snippet
