"""CLI entry point for the Ninety-Nine OS 24/7 Headless Hub (Zero-Qt, v2.5 / PR-93)."""

from __future__ import annotations

import argparse
import os
import secrets
import signal
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from nnos.bootstrap import build_runtime
from nnos.config.paths import StorageConfig
from nnos.config.secure_store import SecureStore, default_secure_store_path
from nnos.config.store_profiles import (
    StoreProfile,
    get_store_profiles,
    initialize_store_profile,
)
from nnos.hub.api_server import HubApiServer
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.self_update import run_hub_self_update

DEFAULT_STORE_ID = "ninety_nine"
_MOBILE_TOKEN_SECRET_KEY = "mobile_hub_api_token"


def parse_hub_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m nnos --headless",
        description="Run the Ninety-Nine OS 24/7 Headless Hub (Zero-Qt).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8799, help="Bind port (default: 8799)")
    parser.add_argument(
        "--stores",
        default="ninety_nine,damine",
        help="Comma-separated store IDs to boot (default: ninety_nine,damine)",
    )
    parser.add_argument(
        "--data-root",
        default=os.environ.get("NNOS_APP_ROOT", ""),
        help="Optional master store data root (e.g. C:\\OS\\data or D:\\OS\\data)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("NNOS_HUB_API_TOKEN", ""),
        help="Bearer API token (defaults to NNOS_HUB_API_TOKEN or saved SecureStore token)",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def _resolve_store_profiles(
    master_storage: StorageConfig,
    store_ids: Sequence[str],
) -> list[StoreProfile]:
    all_profiles = {p.profile_id: p for p in get_store_profiles(master_storage)}
    selected: list[StoreProfile] = []
    for sid in store_ids:
        profile = all_profiles.get(sid)
        if profile is None:
            raise ValueError(
                f"Unknown store_id {sid!r}. Supported: {', '.join(sorted(all_profiles))}"
            )
        selected.append(profile)
    return selected


def _resolve_api_token(explicit_token: str, master_storage: StorageConfig) -> str:
    cleaned = str(explicit_token or "").strip()
    if cleaned:
        return cleaned
    try:
        store = SecureStore(default_secure_store_path(master_storage))
        saved = str(store.get(_MOBILE_TOKEN_SECRET_KEY) or "").strip()
        if saved:
            return saved
        generated = secrets.token_urlsafe(24)
        store.set(_MOBILE_TOKEN_SECRET_KEY, generated)
        return generated
    except Exception:
        return secrets.token_urlsafe(24)


def _build_headless_runtimes(
    master_storage: StorageConfig,
    profiles: Sequence[StoreProfile],
) -> dict[str, Any]:
    os.environ["NNOS_CHROME_BACKGROUND_MODE"] = "true"
    runtimes: dict[str, Any] = {}
    for profile in profiles:
        initialize_store_profile(profile, master_storage)
        profile_storage = StorageConfig.load(
            app_root=profile.app_root,
            model_cache_root=profile.model_cache_root,
        )
        rt = build_runtime(
            storage_config=profile_storage,
            plain_description=profile.plain_description,
            force_disable_watermark=profile.force_disable_watermark,
            shared_secrets_path=profile.shared_secrets_path,
            store_id=profile.profile_id,
        )
        set_bg = getattr(rt, "set_chrome_background_mode", None)
        if callable(set_bg):
            set_bg(True)
        else:
            rt.chrome_background_mode = True
        runtimes[profile.profile_id] = rt
    return runtimes


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_hub_args(argv)
    store_ids = [s.strip() for s in str(args.stores).split(",") if s.strip()] or [DEFAULT_STORE_ID]

    app_root_arg = str(args.data_root or "").strip()
    master_storage = StorageConfig.load(app_root=Path(app_root_arg) if app_root_arg else None)
    master_storage.ensure_directories()

    profiles = _resolve_store_profiles(master_storage, store_ids)
    api_token = _resolve_api_token(str(args.token or ""), master_storage)
    runtimes = _build_headless_runtimes(master_storage, profiles)

    def _persist_rotated_token(new_token: str) -> None:
        try:
            store = SecureStore(default_secure_store_path(master_storage))
            store.set(_MOBILE_TOKEN_SECRET_KEY, new_token)
            print("[Ninety-Nine OS Hub v2.5] Mobile Pairing Token rotated via remote API.")
        except Exception as exc:
            print(f"[Ninety-Nine OS Hub v2.5] Failed to persist rotated token: {exc}")

    stop_event = threading.Event()
    repo_dir = Path(__file__).resolve().parents[3]

    def _handle_remote_self_update(force_restart: bool) -> dict[str, Any]:
        res = run_hub_self_update(
            repo_dir,
            force_restart=force_restart,
            on_restart=stop_event.set,
        )
        print(
            f"[Ninety-Nine OS Hub v2.5] Remote self-update: "
            f"{res.get('before_commit')} -> {res.get('after_commit')} "
            f"(updated={res.get('updated')}, restarting={res.get('restarting')})"
        )
        return res

    daemon = HeadlessHubDaemon(runtimes=runtimes)
    server = HubApiServer(
        daemon,
        host=args.host,
        port=args.port,
        api_token=api_token,
        on_token_rotated=_persist_rotated_token,
        on_self_update=_handle_remote_self_update,
    )

    def _handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    daemon.start()
    host, port = server.start()
    print(
        f"[Ninety-Nine OS Hub v2.5] Listening on http://{host}:{port} "
        f"(stores={store_ids}, data_root={master_storage.app_root})"
    )
    print(f"[Ninety-Nine OS Hub v2.5] Mobile Pairing Token: {api_token}")
    try:
        while not stop_event.is_set():
            stop_event.wait(1.0)
    finally:
        server.stop()
        daemon.stop()
        for rt in runtimes.values():
            close_fn = getattr(rt, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
    return 0


__all__ = [
    "DEFAULT_STORE_ID",
    "_build_headless_runtimes",
    "_resolve_api_token",
    "_resolve_store_profiles",
    "main",
    "parse_hub_args",
]
