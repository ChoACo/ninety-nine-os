"""Storage path governance and local AI model cache isolation.

Ensures SQLite WAL stays on fast NVMe storage while multi-gigabyte AI weights
(SigLIP, BiRefNet, PaddleOCR, CatVTON, U2Net) and 30-day cold media archives
can be relocated to any drive via environment variables or ``config.toml``
without polluting ``%USERPROFILE%\\.cache``.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path

MODEL_CACHE_ENV_KEYS: tuple[str, ...] = (
    "HF_HOME",
    "HUGGINGFACE_HUB_CACHE",
    "TORCH_HOME",
    "PADDLE_HOME",
    "PADDLE_PDX_CACHE_DIR",
    "RAPIDOCR_HOME",
    "U2NET_HOME",
    "REMBG_HOME",
    "ORT_TENSORRT_CACHE_PATH",
    "NUMBA_CACHE_DIR",
)


def default_app_root(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve the default application root directory for the current platform."""
    env = os.environ if environ is None else environ
    explicit = env.get("NNOS_APP_ROOT", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve(strict=False)

    local_app_data = env.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return (Path(local_app_data) / "NinetyNineOS").resolve(strict=False)

    return (Path.home() / ".local" / "share" / "ninety-nine-os").resolve(strict=False)


def _norm_path(raw: str | Path) -> Path:
    return Path(raw).expanduser().resolve(strict=False)


@dataclass(frozen=True, slots=True)
class StorageConfig:
    """Immutable storage topology for ledger DB, AI model cache, and media tiers."""

    app_root: Path
    ledger_db_path: Path
    model_cache_root: Path
    hot_media_root: Path
    cold_archive_root: Path
    forensics_root: Path
    archive_after_days: int = 30

    def __post_init__(self) -> None:
        if self.archive_after_days < 1:
            raise ValueError(f"archive_after_days must be >= 1, got {self.archive_after_days}")

    @classmethod
    def load(
        cls,
        *,
        config_file: str | Path | None = None,
        environ: Mapping[str, str] | None = None,
        app_root: str | Path | None = None,
        ledger_db_path: str | Path | None = None,
        model_cache_root: str | Path | None = None,
        hot_media_root: str | Path | None = None,
        cold_archive_root: str | Path | None = None,
        forensics_root: str | Path | None = None,
        archive_after_days: int | None = None,
    ) -> StorageConfig:
        """Load storage paths with precedence: kwargs > NNOS_* env > config.toml > defaults."""
        env = os.environ if environ is None else environ

        preliminary_root = _norm_path(app_root) if app_root is not None else default_app_root(env)

        resolved_cfg_path: Path | None = None
        if config_file is not None:
            resolved_cfg_path = _norm_path(config_file)
        elif env.get("NNOS_CONFIG_FILE", "").strip():
            resolved_cfg_path = _norm_path(env["NNOS_CONFIG_FILE"].strip())
        else:
            candidate = preliminary_root / "config.toml"
            if candidate.is_file():
                resolved_cfg_path = candidate

        toml_storage: dict[str, object] = {}
        if resolved_cfg_path is not None and resolved_cfg_path.is_file():
            parsed = tomllib.loads(resolved_cfg_path.read_text(encoding="utf-8"))
            section = parsed.get("storage", {})
            if isinstance(section, dict):
                toml_storage = section

        # Re-evaluate app_root if specified in config.toml and not overridden by kwargs/env
        if app_root is not None:
            final_root = _norm_path(app_root)
        elif env.get("NNOS_APP_ROOT", "").strip():
            final_root = _norm_path(env["NNOS_APP_ROOT"].strip())
        elif (
            isinstance(toml_storage.get("app_root"), str) and str(toml_storage["app_root"]).strip()
        ):
            final_root = _norm_path(str(toml_storage["app_root"]).strip())
        else:
            final_root = preliminary_root

        def pick_path(
            kw_val: str | Path | None,
            env_key: str,
            toml_key: str,
            default_rel: Path,
        ) -> Path:
            if kw_val is not None:
                return _norm_path(kw_val)
            env_val = env.get(env_key, "").strip()
            if env_val:
                return _norm_path(env_val)
            toml_val = toml_storage.get(toml_key)
            if isinstance(toml_val, str) and toml_val.strip():
                return _norm_path(toml_val.strip())
            return (final_root / default_rel).resolve(strict=False)

        if archive_after_days is not None:
            final_days = int(archive_after_days)
        elif env.get("NNOS_ARCHIVE_AFTER_DAYS", "").strip():
            final_days = int(env["NNOS_ARCHIVE_AFTER_DAYS"].strip())
        elif toml_storage.get("archive_after_days") is not None:
            raw_days = toml_storage["archive_after_days"]
            if not isinstance(raw_days, (int, str)):
                raise ValueError(f"Invalid archive_after_days in config.toml: {raw_days!r}")
            final_days = int(raw_days)
        else:
            final_days = 30

        return cls(
            app_root=final_root,
            ledger_db_path=pick_path(
                ledger_db_path,
                "NNOS_LEDGER_DB_PATH",
                "ledger_db_path",
                Path("ledger") / "nnos.sqlite3",
            ),
            model_cache_root=pick_path(
                model_cache_root,
                "NNOS_MODEL_CACHE_ROOT",
                "model_cache_root",
                Path("models"),
            ),
            hot_media_root=pick_path(
                hot_media_root,
                "NNOS_HOT_MEDIA_ROOT",
                "hot_media_root",
                Path("hot_media"),
            ),
            cold_archive_root=pick_path(
                cold_archive_root,
                "NNOS_COLD_ARCHIVE_ROOT",
                "cold_archive_root",
                Path("cold_archive"),
            ),
            forensics_root=pick_path(
                forensics_root,
                "NNOS_FORENSICS_ROOT",
                "forensics_root",
                Path("forensics"),
            ),
            archive_after_days=final_days,
        )

    def ensure_directories(self) -> None:
        """Create required storage directories on their configured drives."""
        self.app_root.mkdir(parents=True, exist_ok=True)
        (self.app_root / "media_vault").mkdir(parents=True, exist_ok=True)
        (self.app_root / "studio_backgrounds").mkdir(parents=True, exist_ok=True)
        self.ledger_db_path.parent.mkdir(parents=True, exist_ok=True)
        self.model_cache_root.mkdir(parents=True, exist_ok=True)
        self.hot_media_root.mkdir(parents=True, exist_ok=True)
        self.cold_archive_root.mkdir(parents=True, exist_ok=True)
        self.forensics_root.mkdir(parents=True, exist_ok=True)

    @property
    def media_vault_dir(self) -> Path:
        """OS-owned working-master directory, independent of source folders."""
        return self.app_root / "media_vault"

    def model_cache_env_map(self) -> dict[str, str]:
        """Compute deterministic environment variables confining all AI weights."""
        hf_home = self.model_cache_root
        rembg_home = self.model_cache_root / "rembg"
        paddle_home = self.model_cache_root / "paddle"
        rapidocr_home = self.model_cache_root / "rapidocr"
        return {
            "HF_HOME": str(hf_home),
            "HUGGINGFACE_HUB_CACHE": str(hf_home / "hub"),
            "TORCH_HOME": str(self.model_cache_root / "torch"),
            "PADDLE_HOME": str(paddle_home),
            "PADDLE_PDX_CACHE_DIR": str(paddle_home / "pdx"),
            "RAPIDOCR_HOME": str(rapidocr_home),
            "U2NET_HOME": str(rembg_home / "models" / "u2net"),
            "REMBG_HOME": str(rembg_home),
            "ORT_TENSORRT_CACHE_PATH": str(self.model_cache_root / "onnx_trt"),
            "NUMBA_CACHE_DIR": str(self.model_cache_root / "numba"),
        }


def apply_model_cache_environment(
    config: StorageConfig,
    *,
    environ: MutableMapping[str, str] | None = None,
    create_dirs: bool = True,
) -> dict[str, str]:
    """Bind AI framework cache environment variables to ``config.model_cache_root``."""
    target_env = os.environ if environ is None else environ
    applied = config.model_cache_env_map()
    if create_dirs:
        config.model_cache_root.mkdir(parents=True, exist_ok=True)
        for dir_str in applied.values():
            Path(dir_str).mkdir(parents=True, exist_ok=True)
    for key, value in applied.items():
        target_env[key] = value
    return applied
