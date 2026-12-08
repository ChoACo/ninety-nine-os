from __future__ import annotations

from pathlib import Path

import pytest

from nnos.config.paths import (
    MODEL_CACHE_ENV_KEYS,
    StorageConfig,
    apply_model_cache_environment,
)


def test_config_toml_relocates_model_cache_and_cold_archive_roots(tmp_path: Path) -> None:
    nvme_drive = tmp_path / "C_NVMe_App"
    ai_drive = tmp_path / "D_SSD_Models" / "NNOS_Weights"
    archive_drive = tmp_path / "E_HDD_Cold" / "NNOS_30d_Archive"
    cfg_file = tmp_path / "config.toml"

    cfg_file.write_text(
        f"""
[storage]
app_root = '{nvme_drive.as_posix()}'
model_cache_root = '{ai_drive.as_posix()}'
cold_archive_root = '{archive_drive.as_posix()}'
archive_after_days = 45
""",
        encoding="utf-8",
    )

    cfg = StorageConfig.load(config_file=cfg_file, environ={})
    assert cfg.app_root == nvme_drive.resolve(strict=False)
    assert cfg.ledger_db_path == (nvme_drive / "ledger" / "nnos.sqlite3").resolve(strict=False)
    assert cfg.model_cache_root == ai_drive.resolve(strict=False)
    assert cfg.cold_archive_root == archive_drive.resolve(strict=False)
    assert cfg.archive_after_days == 45


def test_environment_variables_override_config_toml(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        f"""
[storage]
model_cache_root = '{(tmp_path / "from_toml_models").as_posix()}'
cold_archive_root = '{(tmp_path / "from_toml_archive").as_posix()}'
archive_after_days = 30
""",
        encoding="utf-8",
    )

    env_models = tmp_path / "from_env_models"
    env_archive = tmp_path / "from_env_archive"
    fake_env = {
        "NNOS_CONFIG_FILE": str(cfg_file),
        "NNOS_APP_ROOT": str(tmp_path / "env_root"),
        "NNOS_MODEL_CACHE_ROOT": str(env_models),
        "NNOS_COLD_ARCHIVE_ROOT": str(env_archive),
        "NNOS_ARCHIVE_AFTER_DAYS": "21",
    }

    cfg = StorageConfig.load(environ=fake_env)
    assert cfg.model_cache_root == env_models.resolve(strict=False)
    assert cfg.cold_archive_root == env_archive.resolve(strict=False)
    assert cfg.archive_after_days == 21


def test_apply_model_cache_environment_isolates_all_ml_caches(tmp_path: Path) -> None:
    user_home_cache = tmp_path / "Users" / "operator" / ".cache"
    isolated_models_dir = tmp_path / "DedicatedDrive" / "AI_Cache"

    cfg = StorageConfig.load(
        app_root=tmp_path / "AppRoot",
        model_cache_root=isolated_models_dir,
        environ={},
    )

    sandbox_env: dict[str, str] = {
        "PATH": "/usr/bin",
        "HF_HOME": str(user_home_cache / "huggingface"),
    }
    applied = apply_model_cache_environment(cfg, environ=sandbox_env, create_dirs=True)

    assert set(applied.keys()) == set(MODEL_CACHE_ENV_KEYS)
    assert sandbox_env["PATH"] == "/usr/bin"
    assert not user_home_cache.exists()

    for key in MODEL_CACHE_ENV_KEYS:
        assigned_path = Path(sandbox_env[key])
        assert assigned_path.is_dir()
        assert assigned_path.resolve() == isolated_models_dir.resolve() or (
            isolated_models_dir.resolve() in assigned_path.resolve().parents
        )


def test_invalid_archive_days_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="archive_after_days must be >= 1"):
        StorageConfig.load(app_root=tmp_path, archive_after_days=0, environ={})
