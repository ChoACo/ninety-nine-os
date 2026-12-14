"""PR-86: Zero-Qt embedded mobile web server bridge for the Main-PC desktop OS."""

from __future__ import annotations

import logging
import secrets
from typing import Any

from nnos.hub.api_server import HubApiServer
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine

logger = logging.getLogger(__name__)

DEFAULT_MOBILE_WEB_HOST = "0.0.0.0"
DEFAULT_MOBILE_WEB_PORT = 8799


class EmbeddedMobileHubBridge:
    """Hosts ``HubApiServer`` inside the desktop OS without duplicating clockwork loops.

    Unlike standalone ``HeadlessHubDaemon.start()``, this bridge intentionally does
    NOT start the daemon's polling thread because the desktop Qt shell already drives
    ``AutonomousClockworkEngine`` on its own timer.
    """

    def __init__(
        self,
        *,
        host: str = DEFAULT_MOBILE_WEB_HOST,
        port: int = DEFAULT_MOBILE_WEB_PORT,
        api_token: str = "",
    ) -> None:
        self._host = str(host or DEFAULT_MOBILE_WEB_HOST)
        self._port = int(port)
        self._api_token = api_token.strip() or secrets.token_urlsafe(24)
        self._daemon: HeadlessHubDaemon | None = None
        self._server: HubApiServer | None = None

    @property
    def api_token(self) -> str:
        return self._api_token

    @property
    def daemon(self) -> HeadlessHubDaemon | None:
        return self._daemon

    @property
    def server(self) -> HubApiServer | None:
        return self._server

    @property
    def is_running(self) -> bool:
        return self._server is not None

    @property
    def access_url(self) -> str:
        if self._server is None:
            return ""
        return self._server.access_url

    def register_store(
        self,
        store_id: str,
        runtime: Any,
        *,
        engine: AutonomousClockworkEngine | None = None,
    ) -> tuple[str, int] | None:
        """Register a mounted store and lazily start the embedded HTTP/SSE server."""
        if self._daemon is None:
            engines_map = {store_id: engine} if engine is not None else None
            self._daemon = HeadlessHubDaemon(
                runtimes={store_id: runtime},
                engines=engines_map,
                mode="embedded_mobile_web_v2_3",
            )
        else:
            self._daemon.register_store(store_id, runtime, engine=engine)

        if self._server is None:
            server = HubApiServer(
                self._daemon,
                host=self._host,
                port=self._port,
                api_token=self._api_token,
            )
            try:
                addr = server.start()
            except OSError as exc:
                logger.warning(
                    "모바일 관제 웹 서버 시작 실패 (%s:%s): %s",
                    self._host,
                    self._port,
                    exc,
                )
                return None
            self._server = server
            logger.info("모바일 관제 웹 서버 가동: %s", server.access_url)
            return addr
        return self._server.server_address

    def publish_event(
        self,
        event_type: str,
        store_id: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        if self._daemon is not None:
            self._daemon.publish_event(event_type, store_id, payload)

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.stop()
            except Exception as exc:
                logger.debug("모바일 관제 웹 서버 종료 경고: %s", exc)
            self._server = None
        if self._daemon is not None:
            self._daemon.stop()
            self._daemon = None


__all__ = [
    "DEFAULT_MOBILE_WEB_HOST",
    "DEFAULT_MOBILE_WEB_PORT",
    "EmbeddedMobileHubBridge",
]
