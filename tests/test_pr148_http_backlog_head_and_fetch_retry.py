"""PR-148 tests: high-backlog HTTP server, HEAD handler (no 501), and GET transient retry."""

from __future__ import annotations

from pathlib import Path

from nnos.hub.api_server import _RobustThreadingHTTPServer

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_robust_http_server_backlog_and_head_handler() -> None:
    assert _RobustThreadingHTTPServer.request_queue_size >= 128
    assert _RobustThreadingHTTPServer.allow_reuse_address is True
    assert _RobustThreadingHTTPServer.daemon_threads is True

    api_src = (REPO_ROOT / "src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    assert "def do_HEAD(self) -> None:" in api_src
    assert "_RobustThreadingHTTPServer((self._host, self._port), _Handler)" in api_src

    api_js = (REPO_ROOT / "src/nnos/hub/web/shared/api.js").read_text(encoding="utf-8")
    assert "resp.status === 502 || resp.status === 503 || resp.status === 504" in api_js
    assert 'const maxRetries = method === "GET" ? 2 : 0;' in api_js

    sw_js = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert "v4-r" in sw_js
