"""Unit tests for PR-93: Headless Hub CLI boot wiring & laptop launcher script."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from nnos.config.paths import StorageConfig

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_start_headless_hub_ps1_script_exists() -> None:
    script = REPO_ROOT / "scripts" / "start_headless_hub.ps1"
    assert script.is_file()
    content = script.read_text(encoding="utf-8")
    assert "--headless" in content
    assert "--data-root" in content
    assert "Start-Sleep" in content


def test_headless_cli_parse_and_profile_wiring(tmp_path: Path, monkeypatch) -> None:
    try:
        from nnos.hub import cli
    except SyntaxError:
        pytest.skip("Python 3.12 syntax in transitive channel imports requires Python 3.12")

    args = cli.parse_hub_args(
        [
            "--host",
            "0.0.0.0",
            "--port",
            "8799",
            "--stores",
            "ninety_nine,damine",
            "--data-root",
            str(tmp_path / "data"),
            "--token",
            "my-secret-token",
        ]
    )
    assert args.host == "0.0.0.0"
    assert args.port == 8799
    assert args.token == "my-secret-token"
    assert args.data_root == str(tmp_path / "data")

    master_storage = StorageConfig.load(app_root=tmp_path / "data")
    profiles = cli._resolve_store_profiles(master_storage, ["ninety_nine", "damine"])
    assert [p.profile_id for p in profiles] == ["ninety_nine", "damine"]
    assert profiles[0].plain_description is False
    assert profiles[1].plain_description is True
    assert profiles[1].force_disable_watermark is True

    calls: list[dict] = []

    def _fake_build_runtime(
        *,
        storage_config,
        plain_description,
        force_disable_watermark,
        shared_secrets_path,
        store_id,
    ):
        calls.append(
            {
                "app_root": storage_config.app_root,
                "plain_description": plain_description,
                "force_disable_watermark": force_disable_watermark,
                "store_id": store_id,
            }
        )
        return SimpleNamespace(store_id=store_id)

    monkeypatch.setattr(cli, "build_runtime", _fake_build_runtime)
    runtimes = cli._build_headless_runtimes(master_storage, profiles)
    assert set(runtimes.keys()) == {"ninety_nine", "damine"}
    assert len(calls) == 2
    assert calls[1]["store_id"] == "damine"
    assert calls[1]["plain_description"] is True
    assert calls[1]["force_disable_watermark"] is True
    assert calls[1]["app_root"].name == "data_damine"
