"""PR-145 tests: verify Band remote login feature is completely removed."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_band_remote_login_completely_removed() -> None:
    rl_path = REPO_ROOT / "src/nnos/hub/band_remote_login.py"
    if rl_path.exists():
        rl_txt = rl_path.read_text(encoding="utf-8")
        assert "class " not in rl_txt and "def " not in rl_txt

    api_src = (REPO_ROOT / "src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    assert "remote-login" not in api_src
    assert "remote_login" not in api_src

    daemon_src = (REPO_ROOT / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    assert "band_remote_login" not in daemon_src
    assert "start_band_remote_login" not in daemon_src
    assert "submit_band_remote_login_otp" not in daemon_src
    assert "poll_band_remote_login" not in daemon_src

    su_src = (REPO_ROOT / "src/nnos/hub/self_update.py").read_text(encoding="utf-8")
    assert "band_remote_login" not in su_src

    app_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert "openBandRemoteLoginSheet" not in app_js
    assert "band-remote-login-btn" not in app_js
    assert "remote-login" not in app_js

    sw_js = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert "v4-p" in sw_js
    assert "exec(_su._VERIFY_IMPORT_SNIPPET)" in su_src
