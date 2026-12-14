"""CLI entry point for the Ninety-Nine OS 24/7 Headless Mini-PC Hub (v2.5)."""

from __future__ import annotations

import argparse
import os
import signal
import threading
from collections.abc import Sequence

from nnos.bootstrap import build_runtime
from nnos.config.store_profiles import DEFAULT_STORE_ID, get_store_profile
from nnos.hub.api_server import HubApiServer
from nnos.hub.daemon import HeadlessHubDaemon


def parse_hub_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m nnos.hub",
        description="Run the Ninety-Nine OS 24/7 Headless Mini-PC Hub (zero-Qt).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8799, help="Bind port (default: 8799)")
    parser.add_argument(
        "--stores",
        default="ninety_nine,damine",
        help="Comma-separated store IDs to boot (default: ninety_nine,damine)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("NNOS_HUB_API_TOKEN", ""),
        help="Bearer API token (or set NNOS_HUB_API_TOKEN env var)",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_hub_args(argv)
    store_ids = [s.strip() for s in str(args.stores).split(",") if s.strip()] or [DEFAULT_STORE_ID]

    runtimes = {}
    for store_id in store_ids:
        profile = get_store_profile(store_id)
        runtimes[store_id] = build_runtime(
            data_root=profile.data_root,
            store_id=store_id,
            store_profile=profile,
        )

    daemon = HeadlessHubDaemon(runtimes=runtimes)
    server = HubApiServer(
        daemon,
        host=args.host,
        port=args.port,
        api_token=str(args.token or ""),
    )

    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    daemon.start()
    host, port = server.start()
    print(f"[Ninety-Nine OS Hub v2.5] Listening on http://{host}:{port} (stores={store_ids})")
    try:
        while not stop_event.is_set():
            stop_event.wait(1.0)
    finally:
        server.stop()
        daemon.stop()
        for rt in runtimes.values():
            try:
                rt.close()
            except Exception:
                pass
    return 0


__all__ = ["main", "parse_hub_args"]
