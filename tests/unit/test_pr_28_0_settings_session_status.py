from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication, QPushButton

from nnos.bootstrap import NnosRuntime
from nnos.config.paths import StorageConfig
from nnos.hud.views.settings_view import SettingsView


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-28-0-tests"])


class _MemorySecureStore:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, key: str) -> str:
        return self.values.get(key, "")

    def set(self, key: str, value: str) -> None:
        if value:
            self.values[key] = value
        else:
            self.values.pop(key, None)


class _FakeTransport:
    def __init__(self, profile_dir: Path) -> None:
        self.profile_dir = profile_dir

    def check_transport(self) -> SimpleNamespace:
        return SimpleNamespace(connected=False)


def _runtime(
    storage: StorageConfig, profile: Path, secure_store: _MemorySecureStore
) -> NnosRuntime:
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.storage = storage
    runtime.secure_store = secure_store  # type: ignore[assignment]
    runtime.channel_registry = SimpleNamespace(
        get=lambda _channel, _account: SimpleNamespace(
            transport=_FakeTransport(profile)
        )
    )  # type: ignore[assignment]
    return runtime


def test_settings_hides_fruits_login_button_and_refreshes_status(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = _MemorySecureStore()
    settings = SettingsView(
        StorageConfig.load(app_root=tmp_path),
        store,  # type: ignore[arg-type]
        login_command=lambda _channel, account: f"확인 {account}",
    )
    labels = {button.text() for button in settings.findChildren(QPushButton)}

    assert not any("후루츠패밀리 로그인" in label for label in labels)
    assert settings.band_price_table.minimumHeight() >= 72
    settings.login_status[("bunjang", "default")].setText("오래된 상태")
    settings._refresh_login_statuses()
    assert settings.login_status[("bunjang", "default")].text() == "확인 status:default"
    settings.close()
    _ = qapp


def test_channel_status_uses_saved_cookies_and_verified_timestamp(
    tmp_path: Path,
) -> None:
    storage = StorageConfig.load(app_root=tmp_path)
    profile = tmp_path / "chrome-profile"
    cookie_file = profile / "Default" / "Network" / "Cookies"
    cookie_file.parent.mkdir(parents=True)
    cookie_file.touch()
    store = _MemorySecureStore()
    runtime = _runtime(storage, profile, store)

    assert runtime.open_channel_login("bunjang", "status:default") == (
        "세션 저장됨 (작업 시 자동 로그인)"
    )
    store.set("session_verified:bunjang:default", "12-12 00:05")
    assert runtime.open_channel_login("bunjang", "status:default") == "로그인됨 (12-12 00:05)"

    cookie_file.unlink()
    assert runtime.open_channel_login("bunjang", "status:default") == "로그인 필요"


def test_chrome_background_toggle_persists_and_emits_signal(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = _MemorySecureStore()
    settings = SettingsView(StorageConfig.load(app_root=tmp_path), store)  # type: ignore[arg-type]
    emitted: list[bool] = []
    settings.chrome_background_changed.connect(emitted.append)

    settings.chrome_background_checkbox.setChecked(True)
    assert store.get("chrome_background_mode") == "true"
    assert emitted == [True]
    settings.chrome_background_checkbox.setChecked(False)
    assert store.get("chrome_background_mode") == "false"
    assert emitted == [True, False]
    settings.close()
    _ = qapp


def test_channel_status_requires_cookie_for_verified_timestamp(tmp_path: Path) -> None:
    storage = StorageConfig.load(app_root=tmp_path)
    store = _MemorySecureStore()
    store.set("session_verified:bunjang:default", "12-12 00:05")
    runtime = _runtime(storage, tmp_path / "missing-profile", store)

    assert runtime.open_channel_login("bunjang", "status:default") == "로그인 필요"


def test_runtime_marks_successful_session_with_display_timestamp(
    tmp_path: Path,
) -> None:
    store = _MemorySecureStore()
    runtime = _runtime(StorageConfig.load(app_root=tmp_path), tmp_path, store)

    runtime.mark_channel_session_verified("band", "slot2")

    assert re.fullmatch(r"\d{2}-\d{2} \d{2}:\d{2}", store.get("session_verified:band:slot2"))
