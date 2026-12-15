"""Lightweight zero-dependency HTTP JSON + SSE API server for Mobile Web & Hub (PR-81 / PR-86)."""

from __future__ import annotations

import hmac
import json
import queue
import secrets
import socket
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from nnos.domain.entities import kst_now
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.web import load_web_asset


def detect_lan_ipv4() -> str:
    """Best-effort detection of this PC's LAN IPv4 address for mobile Wi-Fi access."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.2)
            sock.connect(("8.8.8.8", 80))
            ip = str(sock.getsockname()[0] or "").strip()
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return "127.0.0.1"


class HubApiServer:
    """Serves REST JSON endpoints and real-time SSE events over LAN / Cloudflare Tunnel."""

    def __init__(
        self,
        daemon: HeadlessHubDaemon,
        *,
        host: str = "127.0.0.1",
        port: int = 8799,
        api_token: str = "",
        on_token_rotated: Callable[[str], None] | None = None,
        on_self_update: Callable[[bool], dict[str, Any]] | None = None,
    ) -> None:
        self._daemon = daemon
        self._host = host
        self._port = int(port)
        self._token_lock = threading.RLock()
        self._api_token = api_token.strip()
        self._on_token_rotated = on_token_rotated
        self._on_self_update = on_self_update
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def api_token(self) -> str:
        with self._token_lock:
            return self._api_token

    def rotate_token(self, new_token: str | None = None) -> str:
        """Rotate the live Bearer token atomically without restarting the HTTP server."""
        candidate = str(new_token or "").strip()
        if candidate:
            if len(candidate) < 16:
                raise ValueError("new_token must be at least 16 characters long")
            updated = candidate
        else:
            updated = secrets.token_urlsafe(24)
        with self._token_lock:
            self._api_token = updated
        if callable(self._on_token_rotated):
            try:
                self._on_token_rotated(updated)
            except Exception:
                pass
        self._daemon.publish_event(
            "token_rotated",
            "hub",
            {"rotated_at": kst_now().isoformat()},
        )
        return updated

    @property
    def server_address(self) -> tuple[str, int]:
        if self._httpd is not None:
            addr = self._httpd.server_address
            return (str(addr[0]), int(addr[1]))
        return (self._host, self._port)

    @property
    def access_url(self) -> str:
        host, port = self.server_address
        display_host = detect_lan_ipv4() if host in ("0.0.0.0", "::", "") else host
        return f"http://{display_host}:{port}"

    def start(self) -> tuple[str, int]:
        if self._httpd is not None:
            return self.server_address

        daemon = self._daemon
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def handle_one_request(self) -> None:
                try:
                    super().handle_one_request()
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    self.close_connection = True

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
                expected_token = server_ref.api_token
                if not expected_token:
                    return True
                header = self.headers.get("Authorization", "")
                provided = ""
                if header.startswith("Bearer "):
                    provided = header[7:].strip()
                else:
                    # Support ?token=... for browser EventSource (SSE) which cannot set headers.
                    qs = parse_qs(urlparse(self.path).query)
                    token_vals = qs.get("token")
                    if token_vals:
                        provided = str(token_vals[0] or "").strip()
                if not provided:
                    self._send_json(401, {"error": "Unauthorized"})
                    return False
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
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                if path == "/health":
                    self._send_json(200, daemon.health_snapshot())
                    return
                asset = load_web_asset(path)
                if asset is not None:
                    raw_bytes, content_type = asset
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(raw_bytes)))
                    self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                    self.end_headers()
                    self.wfile.write(raw_bytes)
                    return
                if not self._check_auth():
                    return
                if path == "/api/stores":
                    self._send_json(200, {"stores": list(daemon.store_ids)})
                    return
                if path == "/api/hub/diagnostics":
                    self._send_json(200, daemon.get_hub_diagnostics())
                    return
                if path == "/api/events":
                    self._stream_sse()
                    return
                parts = [p for p in path.split("/") if p]
                if len(parts) == 4 and parts[:2] == ["api", "stores"]:
                    store_id = parts[2]
                    resource = parts[3]
                    try:
                        if resource == "summary":
                            self._send_json(200, daemon.get_store_summary(store_id))
                            return
                        if resource == "mission-control":
                            self._send_json(200, daemon.get_mission_control(store_id))
                            return
                        if resource == "exceptions":
                            self._send_json(200, daemon.get_exceptions(store_id))
                            return
                        if resource == "clockwork":
                            qs = parse_qs(parsed.query)
                            limit = int((qs.get("limit") or ["20"])[0])
                            self._send_json(
                                200,
                                daemon.get_clockwork_status(store_id, activity_limit=limit),
                            )
                            return
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["pickup", "sold"]
                ):
                    store_id = unquote(parts[2])
                    qs = parse_qs(parsed.query)
                    channel = str((qs.get("channel") or ["band"])[0] or "band")
                    period = str((qs.get("period") or ["7d"])[0] or "7d")
                    try:
                        self._send_json(
                            200,
                            daemon.get_pickup_sold(store_id, channel=channel, period=period),
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if (
                    len(parts) == 7
                    and parts[:2] == ["api", "stores"]
                    and parts[3] == "media"
                ):
                    store_id = unquote(parts[2])
                    media_kind = unquote(parts[4])
                    entity_id = unquote(parts[5])
                    qs = parse_qs(parsed.query)
                    size = str((qs.get("size") or ["thumb"])[0] or "thumb")
                    try:
                        idx = int(parts[6])
                        raw_bytes, content_type = daemon.get_media_image(
                            store_id,
                            kind=media_kind,
                            entity_id=entity_id,
                            index=idx,
                            size=size,
                        )
                    except (KeyError, FileNotFoundError) as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(raw_bytes)))
                    self.send_header("Cache-Control", "private, max-age=300")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(raw_bytes)
                    return
                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "overview"]
                ):
                    store_id = unquote(parts[2])
                    qs = parse_qs(parsed.query)
                    try:
                        limit = int((qs.get("limit") or ["40"])[0])
                        self._send_json(200, daemon.get_band_overview(store_id, limit=limit))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "scan", "status"]
                ):
                    store_id = unquote(parts[2])
                    try:
                        self._send_json(200, daemon.get_band_scan_status(store_id))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return
                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["rotation", "candidates"]
                ):
                    store_id = unquote(parts[2])
                    qs = parse_qs(parsed.query)
                    sort_by = str((qs.get("sort") or ["ai"])[0] or "ai")
                    search = str((qs.get("q") or [""])[0] or "")
                    try:
                        limit = int((qs.get("limit") or ["80"])[0])
                        self._send_json(
                            200,
                            daemon.get_rotation_candidates(
                                store_id,
                                sort_by=sort_by,
                                limit=limit,
                                search=search,
                            ),
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["rotation", "publish", "status"]
                ):
                    store_id = unquote(parts[2])
                    try:
                        self._send_json(200, daemon.get_rotation_publish_status(store_id))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return
                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sync", "delta"]
                ):
                    store_id = unquote(parts[2])
                    qs = parse_qs(parsed.query)
                    since = str((qs.get("since") or [""])[0] or "")
                    try:
                        limit = int((qs.get("limit") or ["200"])[0])
                        self._send_json(
                            200,
                            daemon.get_sync_delta(store_id, since=since, limit=limit),
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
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

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3] == "clockwork"
                    and parts[4] in {"pause", "resume"}
                ):
                    store_id = parts[2]
                    paused = parts[4] == "pause"
                    try:
                        self._send_json(
                            200,
                            daemon.set_clockwork_paused(store_id, paused=paused),
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["exceptions", "action"]
                ):
                    store_id = parts[2]
                    action = str(body.get("action") or "").strip()
                    item_id = str(body.get("item_id") or "").strip()
                    raw_price = body.get("price_krw")
                    price_krw = (
                        int(raw_price)
                        if raw_price is not None and not isinstance(raw_price, bool)
                        else None
                    )
                    try:
                        result = daemon.handle_exception_action(
                            store_id,
                            item_id=item_id,
                            action=action,
                            price_krw=price_krw,
                        )
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["pickup", "toggle"]
                ):
                    store_id = unquote(parts[2])
                    channel_code = str(body.get("channel_code") or "").strip()
                    item_key = str(body.get("item_key") or "").strip()
                    picked_up = bool(body.get("picked_up", False))
                    try:
                        result = daemon.toggle_pickup_mark(
                            store_id,
                            channel_code=channel_code,
                            item_key=item_key,
                            picked_up=picked_up,
                        )
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "scan", "start"]
                ):
                    store_id = unquote(parts[2])
                    mode = str(body.get("mode") or "incremental").strip()
                    raw_days = body.get("days", 3)
                    try:
                        days = int(raw_days)
                        result = daemon.start_band_scan(store_id, mode=mode, days=days)
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["rotation", "publish", "start"]
                ):
                    store_id = unquote(parts[2])
                    raw_ids = body.get("sku_ids")
                    sku_ids = list(raw_ids) if isinstance(raw_ids, list) else []
                    raw_price = body.get("start_price_krw")
                    try:
                        start_price = (
                            int(raw_price)
                            if raw_price is not None and str(raw_price).strip() != ""
                            else None
                        )
                        result = daemon.start_rotation_publish(
                            store_id,
                            sku_ids=sku_ids,
                            schedule_date=str(body.get("schedule_date") or ""),
                            start_time=str(body.get("start_time") or "10:00"),
                            interval_minutes=int(body.get("interval_minutes") or 10),
                            start_price_krw=start_price,
                            account_mode=str(body.get("account_mode") or "both"),
                        )
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sync", "sku-upsert"]
                ):
                    store_id = unquote(parts[2])
                    try:
                        self._send_json(200, daemon.sync_upsert_sku(store_id, body))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sync", "media-check"]
                ):
                    store_id = unquote(parts[2])
                    raw_names = body.get("filenames")
                    filenames = [str(x) for x in raw_names] if isinstance(raw_names, list) else []
                    try:
                        self._send_json(
                            200,
                            daemon.sync_check_missing_media(store_id, filenames),
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sync", "media-upload"]
                ):
                    store_id = unquote(parts[2])
                    try:
                        result = daemon.sync_upload_media(
                            store_id,
                            sku_id=str(body.get("sku_id") or ""),
                            filename=str(body.get("filename") or "photo.jpg"),
                            content_b64=str(body.get("content_b64") or ""),
                            sort_order=int(body.get("sort_order") or 0),
                            shot_type=str(body.get("shot_type") or "FRONT"),
                            media_role=str(body.get("media_role") or "STUDIO_SHADOW"),
                            is_primary=bool(body.get("is_primary", True)),
                            media_id=str(body.get("media_id") or ""),
                            target_folder=str(body.get("target_folder") or ""),
                        )
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if path == "/api/hub/token/rotate":
                    try:
                        updated_token = server_ref.rotate_token(
                            str(body.get("new_token") or "").strip() or None
                        )
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "token": updated_token,
                                "rotated_at": kst_now().isoformat(),
                            },
                        )
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if path == "/api/hub/chrome/cleanup":
                    self._send_json(200, daemon.cleanup_stale_chrome())
                    return

                if path == "/api/hub/backup/run":
                    self._send_json(200, daemon.run_daily_sqlite_backup(force=True))
                    return

                if path == "/api/hub/self-update":
                    updater = server_ref._on_self_update
                    if not callable(updater):
                        self._send_json(
                            501,
                            {"error": "Remote self-update is only enabled in headless hub mode"},
                        )
                        return
                    try:
                        force_restart = bool(body.get("force_restart", False))
                        result = updater(force_restart)
                        self._send_json(200, result)
                    except Exception as exc:
                        self._send_json(500, {"error": str(exc)})
                    return

                self._send_json(404, {"error": f"Unknown endpoint: {path}"})

            def _stream_sse(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-transform")
                self.send_header("X-Accel-Buffering", "no")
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


__all__ = ["HubApiServer", "detect_lan_ipv4"]
