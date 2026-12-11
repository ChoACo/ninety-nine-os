"""PR-26.1 mirrored multi-store shell regressions."""

from __future__ import annotations

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.config.paths import StorageConfig
from nnos.config.secure_store import SecureStore, default_secure_store_path
from nnos.hud.app import MissionControlWindow, MultiStoreShellWindow


@pytest.fixture(scope="session", autouse=True)
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-multi-store-tests"])


@pytest.fixture(scope="module")
def shell(tmp_path_factory: pytest.TempPathFactory) -> MultiStoreShellWindow:
    base = tmp_path_factory.mktemp("pr-26-1")
    master_storage = StorageConfig.load(
        app_root=base / "data",
        model_cache_root=base / "model_cache",
        environ={},
    )
    master_storage.ensure_directories()

    master_store = SecureStore(default_secure_store_path(master_storage))
    master_store.set("openrouter_api_key", "sk-or-master-pr261")
    master_store.set("studio_watermark", "true")

    patch = pytest.MonkeyPatch()
    patch.delenv("OPENROUTER_API_KEY", raising=False)
    patch.delenv("NNOS_PLAIN_DESCRIPTION", raising=False)
    window = MultiStoreShellWindow(master_storage=master_storage)
    window.show()
    QApplication.processEvents()
    try:
        yield window
    finally:
        window.close()
        QApplication.processEvents()
        patch.undo()


def test_multi_store_shell_lazy_isolation_and_roundtrip(
    shell: MultiStoreShellWindow,
) -> None:
    # 1) Startup mounts only Ninety-Nine; Damine stays lazy.
    assert shell.store_stack.count() == 1
    assert shell.is_store_initialized("ninety_nine")
    assert not shell.is_store_initialized("damine")
    assert shell.damine_window is None
    assert shell.store_buttons["ninety_nine"].isChecked()
    assert not shell.store_buttons["damine"].isChecked()
    assert shell.windowTitle() == "Ninety-Nine OS · 나인티나인"
    assert "나인티나인" in shell.store_badge.text()
    assert "#10B981" in shell.store_bar.styleSheet()

    ninety_nine = shell.ninety_nine_window
    assert isinstance(ninety_nine, MissionControlWindow)
    assert not ninety_nine.isWindow()
    assert ninety_nine._runtime is not None
    assert ninety_nine._runtime.plain_description is False
    ninety_nine_root = ninety_nine._runtime.storage.app_root
    ninety_nine_db_path = ninety_nine._db.db_path

    # 2) First Damine click lazily builds a full, physically isolated mirror.
    shell.switch_store("damine")
    QApplication.processEvents()

    assert shell.store_stack.count() == 2
    assert shell.is_store_initialized("damine")
    assert shell.store_stack.widget(1) is shell.damine_window
    assert shell.store_stack.currentWidget() is shell.damine_window
    damine = shell.damine_window
    assert isinstance(damine, MissionControlWindow)
    assert not damine.isWindow()
    assert damine is not ninety_nine
    assert damine._db.db_path != ninety_nine_db_path
    assert damine._db.db_path.is_relative_to(damine._runtime.storage.app_root)
    assert damine._runtime.storage.app_root == ninety_nine_root.parent / "data_damine"
    assert damine._runtime.plain_description is True
    assert damine._runtime.force_disable_watermark is True
    assert damine._runtime.studio_watermark is False
    assert damine.settings.studio_watermark_checkbox.isChecked() is False
    assert damine.settings.studio_watermark_checkbox.isEnabled() is False
    assert damine._runtime.openrouter_client is not None

    damine_store = damine.settings._secure_store
    assert damine_store.path != default_secure_store_path(ninety_nine._runtime.storage)
    assert damine_store.get("openrouter_api_key") == "sk-or-master-pr261"
    assert damine_store.get("studio_watermark") == ""

    ninety_nine_tabs = [
        type(ninety_nine.stack.widget(index)).__name__
        for index in range(ninety_nine.stack.count())
    ]
    damine_tabs = [
        type(damine.stack.widget(index)).__name__
        for index in range(damine.stack.count())
    ]
    assert damine_tabs == ninety_nine_tabs
    assert damine.stack.count() == ninety_nine.stack.count()
    assert shell.windowTitle() == "Ninety-Nine OS · 다미네옷가게 (격리 세션)"
    assert "다미네옷가게 · 격리 세션" in shell.store_badge.text()
    assert "#F59E0B" in shell.store_bar.styleSheet()

    # 3) Round-tripping reuses the exact same mounted instances.
    instance_ids = (id(ninety_nine), id(damine))
    shell.switch_store("ninety_nine")
    QApplication.processEvents()
    assert shell.store_stack.currentWidget() is ninety_nine
    shell.switch_store("damine")
    QApplication.processEvents()
    assert shell.store_stack.currentWidget() is damine
    assert (id(shell.ninety_nine_window), id(shell.damine_window)) == instance_ids
    assert shell.store_stack.count() == 2
    assert shell.store_buttons["damine"].isChecked()
    assert shell.windowTitle() == "Ninety-Nine OS · 다미네옷가게 (격리 세션)"
