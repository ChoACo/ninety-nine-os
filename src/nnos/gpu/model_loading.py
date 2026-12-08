"""Model-cache setup and explicit online/offline Hugging Face policy."""

from __future__ import annotations

import os
import sys

from nnos.config.paths import StorageConfig, apply_model_cache_environment

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def is_test_environment() -> bool:
    """Detect pytest and explicit test modes without importing a test framework."""
    return bool(
        "pytest" in sys.modules
        or os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("PYTEST_XDIST_WORKER")
        or os.environ.get("NNOS_TEST_MODE", "").strip().casefold() in _TRUE_VALUES
    )


def model_downloads_allowed() -> bool:
    """Allow runtime downloads unless explicitly offline or running unit tests."""
    offline = os.environ.get("NNOS_OFFLINE_MODELS", "").strip().casefold() in _TRUE_VALUES
    return not offline and not is_test_environment()


def prepare_model_loading() -> dict[str, bool]:
    """Set HF_HOME to the OS-managed models root and return safe load options."""
    allow_download = model_downloads_allowed()
    if not allow_download:
        return {"local_files_only": True}
    config = StorageConfig.load()
    apply_model_cache_environment(config, create_dirs=True)
    return {"local_files_only": False}


__all__ = ["is_test_environment", "model_downloads_allowed", "prepare_model_loading"]
