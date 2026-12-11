"""PR-26.0 isolated multi-store runtime profiles and shared key fallback."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from nnos.bootstrap import NnosRuntime, build_runtime
from nnos.config.paths import StorageConfig
from nnos.config.secure_store import SecureStore, default_secure_store_path
from nnos.config.store_profiles import (
    StoreProfile,
    get_store_profiles,
    initialize_store_profile,
)
from nnos.domain.catalog_copy import format_ninety_nine_description


@dataclass(frozen=True, slots=True)
class _StoreRuntimes:
    master_storage: StorageConfig
    damine_storage: StorageConfig
    profiles: tuple[StoreProfile, StoreProfile]
    ninety_nine: NnosRuntime
    damine: NnosRuntime


@pytest.fixture(scope="module")
def store_runtimes(tmp_path_factory: pytest.TempPathFactory) -> _StoreRuntimes:
    base = tmp_path_factory.mktemp("pr-26-0")
    master_storage = StorageConfig.load(
        app_root=base / "data",
        model_cache_root=base / "model_cache",
        environ={},
    )
    master_storage.ensure_directories()

    profiles = get_store_profiles(master_storage)
    damine_profile = profiles[1]
    initialize_store_profile(damine_profile, master_storage)
    damine_storage = StorageConfig.load(
        app_root=damine_profile.app_root,
        model_cache_root=damine_profile.model_cache_root,
        environ={},
    )
    damine_storage.ensure_directories()

    master_secrets = SecureStore(default_secure_store_path(master_storage))
    master_secrets.set("openrouter_api_key", "sk-or-master-pr260")
    master_secrets.set("studio_watermark", "true")

    ninety_nine_runtime: NnosRuntime | None = None
    damine_runtime: NnosRuntime | None = None
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.delenv("OPENROUTER_API_KEY", raising=False)
            patch.delenv("NNOS_PLAIN_DESCRIPTION", raising=False)
            ninety_nine_runtime = build_runtime(
                master_storage,
                plain_description=profiles[0].plain_description,
                force_disable_watermark=profiles[0].force_disable_watermark,
                shared_secrets_path=profiles[0].shared_secrets_path,
            )
            damine_runtime = build_runtime(
                damine_storage,
                plain_description=damine_profile.plain_description,
                force_disable_watermark=damine_profile.force_disable_watermark,
                shared_secrets_path=damine_profile.shared_secrets_path,
            )
        yield _StoreRuntimes(
            master_storage=master_storage,
            damine_storage=damine_storage,
            profiles=profiles,
            ninety_nine=ninety_nine_runtime,
            damine=damine_runtime,
        )
    finally:
        for runtime in (ninety_nine_runtime, damine_runtime):
            if runtime is not None:
                runtime.shutdown()


def _chrome_profile_dirs(runtime: NnosRuntime) -> set[Path]:
    return {
        Path(transport.profile_dir)
        for transport in runtime.channel_registry.transports()
        if getattr(transport, "profile_dir", None) is not None
    }


def test_runtimes_keep_database_and_chrome_profiles_physically_separate(
    store_runtimes: _StoreRuntimes,
) -> None:
    ninety_nine = store_runtimes.ninety_nine
    damine = store_runtimes.damine

    assert ninety_nine.plain_description is False
    assert damine.plain_description is True
    assert damine.force_disable_watermark is True

    assert ninety_nine.db.db_path == store_runtimes.master_storage.ledger_db_path
    assert damine.db.db_path == store_runtimes.damine_storage.ledger_db_path
    assert ninety_nine.db.db_path != damine.db.db_path
    assert not damine.db.db_path.is_relative_to(ninety_nine.db.db_path.parent)

    ninety_nine_profiles = _chrome_profile_dirs(ninety_nine)
    damine_profiles = _chrome_profile_dirs(damine)
    assert ninety_nine_profiles
    assert damine_profiles
    assert ninety_nine_profiles.isdisjoint(damine_profiles)
    assert all(
        path.is_relative_to(store_runtimes.master_storage.app_root)
        for path in ninety_nine_profiles
    )
    assert all(
        path.is_relative_to(store_runtimes.damine_storage.app_root)
        for path in damine_profiles
    )


def test_damine_secure_store_falls_back_only_for_shared_api_keys(
    store_runtimes: _StoreRuntimes,
    tmp_path: Path,
) -> None:
    master_path = default_secure_store_path(store_runtimes.master_storage)
    damine_path = default_secure_store_path(store_runtimes.damine_storage)
    assert damine_path != master_path

    master_store = SecureStore(master_path)
    damine_store = SecureStore(
        damine_path,
        fallback_path=store_runtimes.profiles[1].shared_secrets_path,
    )

    assert damine_store.get("openrouter_api_key") == "sk-or-master-pr260"
    assert master_store.get("openrouter_api_key") == "sk-or-master-pr260"
    assert damine_store.get("studio_watermark") == ""
    assert store_runtimes.damine.openrouter_client is not None
    assert store_runtimes.damine.studio_watermark is False

    store_runtimes.damine.configure_studio_preferences(
        {"background_preset": "AUTO", "watermark": True}
    )
    assert store_runtimes.damine.studio_watermark is False

    isolated = SecureStore(tmp_path / "isolated" / "secrets.json", fallback_path=master_path)
    isolated.set("studio_watermark", "false")
    isolated.set("fal_api_key", "fal-damine-only")
    isolated.set("openrouter_api_key", "sk-or-damine-own")
    assert isolated.get("studio_watermark") == "false"
    assert isolated.get("fal_api_key") == "fal-damine-only"
    assert isolated.get("openrouter_api_key") == "sk-or-damine-own"
    assert master_store.get("studio_watermark") == "true"
    assert master_store.get("fal_api_key") == ""
    assert master_store.get("openrouter_api_key") == "sk-or-master-pr260"


def _description_for(runtime: NnosRuntime) -> str:
    return format_ninety_nine_description(
        brand="테스트 브랜드",
        size="FREE",
        condition="양호",
        item_comment="깔끔한 실루엣의 니트입니다.",
        styling_comment="데님 팬츠와 잘 어울립니다.",
        plain_mode=getattr(runtime, "plain_description", False),
    )


def test_same_process_descriptions_keep_each_store_mode(
    store_runtimes: _StoreRuntimes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NNOS_PLAIN_DESCRIPTION", raising=False)

    ninety_nine_description = _description_for(store_runtimes.ninety_nine)
    damine_description = _description_for(store_runtimes.damine)

    assert ninety_nine_description.startswith("[ NINETY-NINE VINTAGE ]")
    assert "[ NOTICE ]" in ninety_nine_description
    assert not damine_description.startswith("[ NINETY-NINE VINTAGE ]")
    assert damine_description.startswith("• Brand : 테스트 브랜드")
    assert "[ NOTICE ]" not in damine_description
    assert "[ ITEM COMMENT ]" in damine_description


def test_initialize_store_profile_copies_backgrounds_only_when_empty(
    tmp_path: Path,
) -> None:
    master_storage = StorageConfig.load(
        app_root=tmp_path / "data",
        model_cache_root=tmp_path / "model_cache",
        environ={},
    )
    master_storage.ensure_directories()
    source = master_storage.app_root / "studio_backgrounds"
    (source / "master-bg.png").write_bytes(b"master-background")

    profiles = get_store_profiles(master_storage)
    damine = profiles[1]
    copied = initialize_store_profile(damine, master_storage)

    target = damine.app_root / "studio_backgrounds"
    assert copied == (target / "master-bg.png",)
    assert (target / "master-bg.png").read_bytes() == b"master-background"
    assert initialize_store_profile(damine, master_storage) == ()
