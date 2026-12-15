"""PR-137 tests: fix daemon get_runtime bug and make Naver QR + 2-digit confirm number default."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_daemon_resolve_store_band_root_has_no_get_runtime_bug() -> None:
    daemon_src = (REPO_ROOT / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    assert "self.get_runtime(" not in daemon_src
    assert "rt = self._runtimes.get(store_id)" in daemon_src
    assert 'mode: str = "qr"' in daemon_src


def test_band_remote_login_supports_naver_oauth_qr_and_2digit_number() -> None:
    rl_src = (REPO_ROOT / "src/nnos/hub/band_remote_login.py").read_text(encoding="utf-8")
    assert "def _ensure_naver_tab(" in rl_src
    assert "def _extract_qr_confirm_number(" in rl_src
    assert '"qr_number": qr_number' in rl_src

    admin_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert 'let activeMode = "qr";' in admin_js
    assert 'id="rlQrNumBanner"' in admin_js
    assert "const startAutoPoll = () => {" in admin_js

    sw_js = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert 'const SHELL_CACHE = "nnos-shell-v4-l";' in sw_js
