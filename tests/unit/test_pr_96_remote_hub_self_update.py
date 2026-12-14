"""Tests for PR-96: One-click remote self-update for the 24/7 Headless Laptop Hub."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest


def _load_run_hub_self_update():
    spec = importlib.util.spec_from_file_location(
        "nnos_hub_self_update_isolated",
        Path(__file__).resolve().parents[2] / "src" / "nnos" / "hub" / "self_update.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.run_hub_self_update


run_hub_self_update = _load_run_hub_self_update()

REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def test_run_hub_self_update_pulls_new_commit_and_triggers_restart(tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare")

    dev = tmp_path / "dev"
    _git(tmp_path, "clone", str(origin), str(dev))
    _git(dev, "config", "user.email", "test@example.com")
    _git(dev, "config", "user.name", "Test")
    (dev / "app.txt").write_text("v1\n", encoding="utf-8")
    _git(dev, "add", "app.txt")
    _git(dev, "commit", "-m", "v1")
    _git(dev, "push", "origin", "HEAD")

    laptop = tmp_path / "laptop"
    _git(tmp_path, "clone", str(origin), str(laptop))

    # Already up to date -> no restart
    restarted_noop = threading.Event()
    res_noop = run_hub_self_update(
        laptop,
        on_restart=restarted_noop.set,
        restart_delay_sec=0.05,
    )
    assert res_noop["ok"] is True
    assert res_noop["updated"] is False
    assert res_noop["restarting"] is False
    assert not restarted_noop.wait(0.15)

    # Push a new commit from dev (Main PC)
    (dev / "app.txt").write_text("v2\n", encoding="utf-8")
    _git(dev, "add", "app.txt")
    _git(dev, "commit", "-m", "v2")
    _git(dev, "push", "origin", "HEAD")

    # Laptop pulls new commit & schedules clean restart
    restarted = threading.Event()
    res_updated = run_hub_self_update(
        laptop,
        on_restart=restarted.set,
        restart_delay_sec=0.05,
    )
    assert res_updated["ok"] is True
    assert res_updated["updated"] is True
    assert res_updated["restarting"] is True
    assert res_updated["before_commit"] != res_updated["after_commit"]
    assert (laptop / "app.txt").read_text(encoding="utf-8").strip() == "v2"
    assert restarted.wait(1.0)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Hub daemon imports Python 3.12 modules")
def test_remote_self_update_http_endpoint_auth_and_dispatch(tmp_path: Path) -> None:
    from nnos.hub.api_server import HubApiServer
    from nnos.hub.daemon import HeadlessHubDaemon
    from nnos.hub.sync_client import RemoteHubSyncClient

    calls: list[bool] = []

    def _fake_update(force_restart: bool) -> dict[str, object]:
        calls.append(force_restart)
        return {
            "ok": True,
            "before_commit": "aaaa111",
            "after_commit": "bbbb222",
            "updated": True,
            "requirements_reinstalled": False,
            "restarting": True,
        }

    rt = SimpleNamespace(db=SimpleNamespace(), storage=SimpleNamespace(app_root=tmp_path))
    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": rt},
        engines={"ninety_nine": SimpleNamespace(pick_next_due_gear=lambda: None)},
    )
    token = "self-update-token-12345678"
    server = HubApiServer(
        daemon,
        host="127.0.0.1",
        port=0,
        api_token=token,
        on_self_update=_fake_update,
    )
    host, port = server.start()
    try:
        base_url = f"http://{host}:{port}"
        unauth = RemoteHubSyncClient(base_url, "wrong-token-00000000")
        with pytest.raises(HTTPError) as exc_info:
            unauth.trigger_remote_self_update()
        assert exc_info.value.code == 401

        client = RemoteHubSyncClient(base_url, token)
        res = client.trigger_remote_self_update(force_restart=True)
        assert res["ok"] is True
        assert res["updated"] is True
        assert res["after_commit"] == "bbbb222"
        assert calls == [True]
    finally:
        server.stop()


def test_pr96_wiring_and_zero_qt_invariants() -> None:
    self_update_src = (REPO_ROOT / "src/nnos/hub/self_update.py").read_text(encoding="utf-8")
    cli_src = (REPO_ROOT / "src/nnos/hub/cli.py").read_text(encoding="utf-8")
    settings_src = (REPO_ROOT / "src/nnos/hud/views/settings_view.py").read_text(encoding="utf-8")

    assert "PyQt6" not in self_update_src
    assert "nnos.hud" not in self_update_src
    assert "run_hub_self_update" in cli_src
    assert "on_self_update" in cli_src
    assert "remote_hub_update_button" in settings_src
    assert "_trigger_remote_hub_update" in settings_src
