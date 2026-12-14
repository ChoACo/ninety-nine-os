"""Lightweight zero-dependency HTTP JSON + SSE API server for Mini-PC Hub (v2.5)."""

from __future__ import annotations

import hmac
import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from nnos.hub.daemon import HeadlessHubDaemon


class HubApiServer:
    """Serves REST JSON endpoints and real-time SSE events over LAN / Cloudflare Tunnel."""

    def __init__(
        self,
        daemon: HeadlessHubDaemon,
        *,
        host: str = "127.0.0.1",
        port: int = 8799,
        api_token: str = "",
    ) -> None:
        self._daemon = daemon
        self._host = host
        self._port = int(port)
        self._api_token = api_token.strip()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def server_address(self) -> tuple[str, int]:
        if self._httpd is not None:
            addr = self._httpd.server_address
            return (str(addr[0]), int(addr[1]))
        return (self._host, self._port)

    def start(self) -> tuple[str, int]:
        if self._httpd is not None:
            return self.server_address

        daemon = self._daemon
        expected_token = self._api_token

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                if not expected_token:
                    return True
                header = self.headers.get("Authorization", "")
                if not header.startswith("Bearer "):
                    self._send_json(401, {"error": "Unauthorized"})
                    return False
                provided = header[7:].strip()
                if not hmac.compare_digest(provided, expected_token):
                    self._send_json(401, {"error": "Invalid bearer token"})
                    return False
                return True

            def _read_json_body(self) -> dict[str, Any]:
                raw_len = int(self.headers.get("Content-Length", "0") or "0")
                if raw_len <= 0:
                    return {}
                raw = self.rfile.read(raw_len)
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}

            def do_OPTIONS(self) -> None:  # noqa: N802
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path.rstrip("/") or "/"
                if path == "/health":
                    self._send_json(200, daemon.health_snapshot())
                    return
                if not self._check_auth():
                    return
                if path == "/api/stores":
                    self._send_json(200, {"stores": list(daemon.store_ids)})
                    return
                if path == "/api/events":
                    self._stream_sse()
                    return
                parts = [p for p in path.split("/") if p]
                if len(parts) == 4 and parts[:2] == ["api", "stores"] and parts[3] == "summary":
                    store_id = parts[2]
                    try:
                        self._send_json(200, daemon.get_store_summary(store_id))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return
                self._send_json(404, {"error": f"Unknown endpoint: {path}"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                path = urlparse(self.path).path.rstrip("/")
                parts = [p for p in path.split("/") if p]
                try:
                    body = self._read_json_body()
                except Exception as exc:
                    self._send_json(400, {"error": f"Invalid JSON body: {exc}"})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["clockwork", "run"]
                ):
                    store_id = parts[2]
                    gear_id = str(body.get("gear_id") or body.get("gear_key") or "").strip() or None
                    try:
                        self._send_json(200, daemon.trigger_gear(store_id, gear_id=gear_id))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sales", "confirm"]
                ):
                    store_id = parts[2]
                    sku_id = str(body.get("sku_id") or "").strip()
                    if not sku_id:
                        self._send_json(400, {"error": "sku_id is required"})
                        return
                    try:
                        result = daemon.confirm_remote_sale(
                            store_id,
                            sku_id=sku_id,
                            sold_price_krw=int(body.get("sold_price_krw", 0)),
                            channel_code=str(body.get("channel_code") or "karrot"),
                            hide_bunjang=bool(body.get("hide_bunjang", True)),
                        )
                        self._send_json(200, result)
                    except (KeyError, ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                self._send_json(404, {"error": f"Unknown endpoint: {path}"})

            def _stream_sse(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    with daemon.event_bus.subscribe() as sub_q:
                        while True:
                            try:
                                ev = sub_q.get(timeout=15.0)
                                self.wfile.write(ev.to_sse_frame())
                                self.wfile.flush()
                            except queue.Empty:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

        self._httpd = ThreadingHTTPServer((self._host, self._port), _Handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="nnos-hub-http",
            daemon=True,
        )
        self._thread.start()
        return self.server_address

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None


__all__ = ["HubApiServer"]
