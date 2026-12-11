"""Per-store runtime profiles for isolated multi-shop coexistence.

Each profile describes one shop that may run inside the same process. The
profile carries its own storage root, description mode, watermark policy, and
the shared master secret file used only for common API credentials.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from nnos.config.paths import StorageConfig
from nnos.config.secure_store import default_secure_store_path

_STUDIO_BACKGROUND_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})


@dataclass(frozen=True, slots=True)
class StoreProfile:
    """Static runtime profile for one storefront."""

    profile_id: str
    display_name: str
    app_root: Path
    model_cache_root: Path
    shared_secrets_path: Path | None
    plain_description: bool
    force_disable_watermark: bool
    accent_color: str


def get_store_profiles(
    master_storage: StorageConfig,
) -> tuple[StoreProfile, StoreProfile]:
    """Return the master Ninety-Nine profile and the isolated Damine profile."""
    ninety_nine = StoreProfile(
        profile_id="ninety_nine",
        display_name="나인티나인",
        app_root=master_storage.app_root,
        model_cache_root=master_storage.model_cache_root,
        shared_secrets_path=None,
        plain_description=False,
        force_disable_watermark=False,
        accent_color="#D4A853",
    )
    damine = StoreProfile(
        profile_id="damine",
        display_name="다미네옷가게",
        app_root=(master_storage.app_root.parent / "data_damine").resolve(strict=False),
        model_cache_root=master_storage.model_cache_root,
        shared_secrets_path=default_secure_store_path(master_storage),
        plain_description=True,
        force_disable_watermark=True,
        accent_color="#D98C7A",
    )
    return ninety_nine, damine


def initialize_store_profile(
    profile: StoreProfile,
    master_storage: StorageConfig,
) -> tuple[Path, ...]:
    """Create the profile root and seed empty studio backgrounds from the master.

    Only non-master profiles are seeded, and only when their
    ``studio_backgrounds`` directory is empty. Existing shop-specific assets are
    never overwritten.
    """
    profile.app_root.mkdir(parents=True, exist_ok=True)
    target = profile.app_root / "studio_backgrounds"
    target.mkdir(parents=True, exist_ok=True)
    if profile.app_root == master_storage.app_root or any(target.iterdir()):
        return ()
    source = master_storage.app_root / "studio_backgrounds"
    if not source.is_dir():
        return ()
    copied: list[Path] = []
    for path in sorted(source.iterdir(), key=lambda item: item.name.casefold()):
        if not path.is_file() or path.suffix.casefold() not in _STUDIO_BACKGROUND_SUFFIXES:
            continue
        destination = target / path.name
        shutil.copy2(path, destination)
        copied.append(destination)
    return tuple(copied)


__all__ = [
    "StoreProfile",
    "get_store_profiles",
    "initialize_store_profile",
]
