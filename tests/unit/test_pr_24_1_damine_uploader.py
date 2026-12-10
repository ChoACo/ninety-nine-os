"""PR-24.1 Damine isolated uploader and plain description regressions."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication, QTabWidget

from nnos.config.paths import StorageConfig
from nnos.domain.catalog_copy import format_ninety_nine_description
from nnos.domain.enums import ChannelCode
from nnos.hud.damine_uploader_app import DamineUploaderWindow
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.ledger.connection import LedgerDatabase

_RUNTIME_COMMANDS = (
    "import_studio_folder",
    "analyze_studio_skus",
    "render_studio_sku",
    "render_premium_tryon",
    "render_openrouter_lookbook",
    "render_studio_with_background",
    "save_studio_sku",
    "update_studio_shot_type",
    "regroup_studio_sku",
    "prepare_channel_listing",
    "publish_bunjang_batch",
    "hide_bunjang_skus",
    "push_bunjang_updates",
    "set_bunjang_hidden_batch",
    "delete_bunjang_remote_and_ledger",
    "record_manual_sale_outcome",
)


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-damine-uploader-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "damine-test.sqlite3")
    yield db
    db.close()


class _FakeTransport:
    def __init__(self) -> None:
        self.foreground_calls = 0
        self.background_calls = 0
        self.attention_callback = None

    def bring_to_foreground(self) -> None:
        self.foreground_calls += 1

    def send_to_background(self) -> None:
        self.background_calls += 1


class _FakeRuntime:
    def __init__(self, transport: _FakeTransport) -> None:
        self.studio_background_preset = "AUTO"
        self.studio_watermark = True
        self._transport = transport
        self.login_calls: list[tuple[str, str]] = []
        self.shutdown_calls = 0
        self.channel_registry = SimpleNamespace(
            get=lambda channel, account: SimpleNamespace(transport=transport)
        )

    def __getattr__(self, name: str):
        if name in _RUNTIME_COMMANDS:
            return lambda *_args, _name=name, **_kwargs: _name
        raise AttributeError(name)

    def configure_studio_preferences(self, preferences: dict[str, object]) -> None:
        self.studio_background_preset = str(preferences.get("background_preset", "AUTO"))
        self.studio_watermark = bool(preferences.get("watermark", True))

    def open_channel_login(self, channel: str, account: str) -> str:
        self.login_calls.append((channel, account))
        return "전용 Chrome 로그인 창 열림"

    def shutdown(self) -> None:
        self.shutdown_calls += 1


def test_plain_description_omits_header_and_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NNOS_PLAIN_DESCRIPTION", "1")

    plain = format_ninety_nine_description(
        brand="다미네옷가게",
        size="FREE",
        condition="양호",
        item_comment="깔끔한 실루엣의 니트입니다.",
        styling_comment="데님 팬츠와 잘 어울립니다.",
    )

    assert plain.startswith("• Brand : 다미네옷가게")
    assert "[ NINETY-NINE VINTAGE ]" not in plain
    assert "[ NOTICE ]" not in plain
    assert "[ ITEM COMMENT ]" in plain
    assert "[ STYLING ]" in plain

    plain_twice = format_ninety_nine_description(
        brand="다미네옷가게",
        size="FREE",
        condition="양호",
        item_comment=plain,
        styling_comment="데님 팬츠와 잘 어울립니다.",
    )
    assert plain_twice == plain

    forced_default = format_ninety_nine_description(
        brand="다미네옷가게",
        size="FREE",
        condition="양호",
        item_comment="깔끔한 실루엣의 니트입니다.",
        plain_mode=False,
    )
    assert forced_default.startswith("[ NINETY-NINE VINTAGE ]")
    assert "[ NOTICE ]" in forced_default

    monkeypatch.delenv("NNOS_PLAIN_DESCRIPTION")
    default = format_ninety_nine_description(
        brand="다미네옷가게",
        size="FREE",
        condition="양호",
        item_comment="깔끔한 실루엣의 니트입니다.",
    )
    assert default.startswith("[ NINETY-NINE VINTAGE ]")
    assert "[ NOTICE ]" in default


def test_damine_window_mounts_only_studio_workspace_and_wires_login(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
    tmp_path: Path,
) -> None:
    storage = StorageConfig.load(
        app_root=tmp_path / "data_damine",
        ledger_db_path=tmp_path / "data_damine" / "ledger" / "damine.sqlite3",
    )
    storage.ensure_directories()
    transport = _FakeTransport()
    runtime = _FakeRuntime(transport)

    window = DamineUploaderWindow(
        ledger_db,
        runtime=runtime,  # type: ignore[arg-type]
        storage=storage,
    )
    try:
        assert runtime.studio_watermark is False
        assert window.windowTitle() == "다미네옷가게 · 번개장터 전용 업로더"
        assert window.mode_badge.text() == "[다미네옷가게 전용 · 격리 모드]"
        assert window.mode_badge.isVisibleTo(window)
        assert isinstance(window.studio, StudioWorkspace)
        assert window.studio._bunjang_batch_command is not None
        assert window.studio._folder_import is not None
        assert window.findChildren(QTabWidget) == []
        assert not hasattr(window, "dashboard")
        assert not hasattr(window, "cashflow")
        assert not hasattr(window, "inventory_matrix")
        assert not hasattr(window, "exceptions")
        assert not hasattr(window, "sidebar")

        window.login_button.click()
        qapp.processEvents()
        assert runtime.login_calls == [(ChannelCode.BUNJANG.value, "default")]
        assert window.session_button.text() == "👁 세션 숨기기"

        window.session_button.click()
        qapp.processEvents()
        assert transport.background_calls == 1
        assert window.session_button.text() == "👁 세션 보기 / 숨기기"

        window.session_button.click()
        qapp.processEvents()
        assert transport.foreground_calls == 1
        assert window.session_button.text() == "👁 세션 숨기기"
    finally:
        window.close()
    assert runtime.shutdown_calls == 1


def test_run_dami_batch_launcher_exists_with_isolated_environment() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    launcher = repo_root / "run_dami.bat"

    assert launcher.is_file()
    text = launcher.read_text(encoding="utf-8")
    assert "@echo off" in text
    assert 'cd /d "%~dp0"' in text
    assert r"set NNOS_APP_ROOT=D:\OS\data_damine" in text
    assert r"set NNOS_MODEL_CACHE_ROOT=D:\OS\data\model_cache" in text
    assert "set NNOS_PLAIN_DESCRIPTION=1" in text
    assert r"set PYTHONPATH=%~dp0src" in text
    assert "-m nnos.hud.damine_uploader_app" in text
