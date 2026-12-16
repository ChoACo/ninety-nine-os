"""Resolve shell-engine data below the OS-managed application root."""

from pathlib import Path

from nnos.config.paths import StorageConfig


def app_data_root() -> Path:
    """Return the configured OS data root instead of shell's legacy C: path."""
    return StorageConfig.load().app_root


__all__ = ["app_data_root"]
