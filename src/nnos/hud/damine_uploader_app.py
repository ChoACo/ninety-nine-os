"""Isolated Bunjang-only uploader for the Damine clothing shop."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, MutableMapping, Sequence
from pathlib import Path

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nnos.bootstrap import NnosRuntime, build_runtime
from nnos.config.paths import StorageConfig
from nnos.domain.enums import ChannelCode
from nnos.hud.theme import DARK_MONOCHROME_QSS, GOLD
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.ledger.connection import LedgerDatabase

DAMINE_APP_ROOT = Path(r"D:\OS\data_damine")
MASTER_APP_ROOT = Path(r"D:\OS\data")
SHARED_MODEL_CACHE_ROOT = MASTER_APP_ROOT / "model_cache"
SHARED_STUDIO_BACKGROUNDS = MASTER_APP_ROOT / "studio_backgrounds"
BACKGROUND_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})


def configure_damine_environment(
    environ: MutableMapping[str, str] | None = None,
    *,
    app_root: str | Path = DAMINE_APP_ROOT,
    shared_model_cache: str | Path = SHARED_MODEL_CACHE_ROOT,
) -> None:
    """Bind isolation environment variables before ``StorageConfig.load()``."""
    env = os.environ if environ is None else environ
    if not env.get("NNOS_APP_ROOT", "").strip():
        env["NNOS_APP_ROOT"] = str(app_root)
    if (
        not env.get("NNOS_MODEL_CACHE_ROOT", "").strip()
        and Path(shared_model_cache).is_dir()
    ):
        env["NNOS_MODEL_CACHE_ROOT"] = str(shared_model_cache)
    env["NNOS_PLAIN_DESCRIPTION"] = "1"


def seed_studio_backgrounds(
    storage: StorageConfig,
    *,
    source: str | Path = SHARED_STUDIO_BACKGROUNDS,
) -> tuple[Path, ...]:
    """Copy master studio backgrounds once so the isolated cutout works immediately."""
    target = storage.app_root / "studio_backgrounds"
    target.mkdir(parents=True, exist_ok=True)
    if any(target.iterdir()):
        return ()
    source_root = Path(source)
    if not source_root.is_dir():
        return ()
    copied: list[Path] = []
    for path in sorted(source_root.iterdir(), key=lambda item: item.name.casefold()):
        if not path.is_file() or path.suffix.casefold() not in BACKGROUND_SUFFIXES:
            continue
        destination = target / path.name
        shutil.copy2(path, destination)
        copied.append(destination)
    return tuple(copied)


def _background_names(storage: StorageConfig) -> tuple[str, ...]:
    root = storage.app_root / "studio_backgrounds"
    if not root.is_dir():
        return ()
    return tuple(
        path.name
        for path in sorted(root.iterdir(), key=lambda item: item.name.casefold())
        if path.is_file() and path.suffix.casefold() in BACKGROUND_SUFFIXES
    )


def _force_damine_studio_preferences(runtime: NnosRuntime) -> None:
    """Disable the 99 / NINETY-NINE watermark regardless of saved secure settings."""
    runtime.studio_watermark = False
    studio_preferences: dict[str, object] = {
        "background_preset": runtime.studio_background_preset or "AUTO",
        "watermark": False,
    }
    runtime.configure_studio_preferences(studio_preferences)


class DamineUploaderWindow(QMainWindow):
    """Single-purpose Damine uploader with no master-OS navigation screens."""

    session_attention = pyqtSignal(str, arguments=())

    def __init__(
        self,
        db: LedgerDatabase | StorageConfig | None = None,
        parent: QWidget | None = None,
        *,
        runtime: NnosRuntime | None = None,
        storage: StorageConfig | None = None,
        shutdown_command: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        if isinstance(db, StorageConfig):
            storage = storage or db
            db = None
        if db is None:
            if runtime is not None:
                db = getattr(runtime, "db", None)
                effective_storage = storage or getattr(runtime, "storage", None)
                if db is None:
                    raise ValueError("Damine uploader runtime is missing its ledger database.")
            else:
                effective_storage = storage or StorageConfig.load()
                runtime = build_runtime(effective_storage)
                db = runtime.db
        else:
            effective_storage = storage or (
                getattr(runtime, "storage", None) if runtime is not None else None
            )
            if effective_storage is None:
                effective_storage = StorageConfig.load(ledger_db_path=db.db_path)
        self._db = db
        self._runtime = runtime
        if runtime is not None:
            _force_damine_studio_preferences(runtime)
        self._storage = effective_storage
        if shutdown_command is not None:
            self._shutdown_command: Callable[[], None] | None = shutdown_command
        elif runtime is not None:
            self._shutdown_command = getattr(runtime, "shutdown", None)
        else:
            self._shutdown_command = None
        self._session_transport: object | None = None
        self._session_visible = False

        self.setWindowTitle("다미네옷가게 · 번개장터 전용 업로더")
        self.setMinimumSize(1100, 700)
        self.resize(1500, 900)

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._build_dedicated_bar())
        self.studio = self._build_studio_workspace()
        layout.addWidget(self.studio, 1)
        self.setCentralWidget(central)
        self.session_attention.connect(self._on_session_attention)
        self._connect_session_transport()

    def _runtime_command(self, name: str) -> Callable[..., object] | None:
        runtime = self._runtime
        return getattr(runtime, name, None) if runtime is not None else None

    def _build_studio_workspace(self) -> StudioWorkspace:
        runtime = self._runtime
        background_default = str(
            getattr(runtime, "studio_background_preset", "AUTO") or "AUTO"
        )
        return StudioWorkspace(
            self._db,
            folder_import=self._runtime_command("import_studio_folder"),
            analyze_command=self._runtime_command("analyze_studio_skus"),
            studio_command=self._runtime_command("render_studio_sku"),
            tryon_command=self._runtime_command("render_premium_tryon"),
            lookbook_command=self._runtime_command("render_openrouter_lookbook"),
            studio_background_command=self._runtime_command(
                "render_studio_with_background"
            ),
            studio_background_default=background_default,
            custom_backgrounds=_background_names(self._storage),
            save_command=self._runtime_command("save_studio_sku"),
            shot_type_command=self._runtime_command("update_studio_shot_type"),
            regroup_command=self._runtime_command("regroup_studio_sku"),
            channel_command=self._runtime_command("prepare_channel_listing"),
            bunjang_batch_command=self._runtime_command("publish_bunjang_batch"),
            hide_bunjang_command=self._runtime_command("hide_bunjang_skus"),
            push_bunjang_updates_command=self._runtime_command(
                "push_bunjang_updates"
            ),
            set_bunjang_hidden_batch_command=self._runtime_command(
                "set_bunjang_hidden_batch"
            ),
            delete_bunjang_remote_command=self._runtime_command(
                "delete_bunjang_remote_and_ledger"
            ),
            record_sale_outcome_command=self._runtime_command(
                "record_manual_sale_outcome"
            ),
        )

    def _build_dedicated_bar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("damineTopBar")
        bar.setFixedHeight(58)
        bar.setStyleSheet(
            "QFrame#damineTopBar { background: #15171C; "
            "border-bottom: 1px solid #262A34; }"
        )
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(10)

        self.mode_badge = QLabel("[다미네옷가게 전용 · 격리 모드]")
        self.mode_badge.setObjectName("damineModeBadge")
        self.mode_badge.setStyleSheet(
            f"color: {GOLD}; background: #2A2416; border: 1px solid {GOLD}; "
            "border-radius: 10px; padding: 5px 12px; font-weight: 800;"
        )
        layout.addWidget(self.mode_badge)

        self.login_button = QPushButton("🔐 어머니 번개장터 로그인")
        self.login_button.setFixedHeight(34)
        self.login_button.setProperty("variant", "primary")
        self.login_button.clicked.connect(self._login_bunjang)
        layout.addWidget(self.login_button)

        self.session_button = QPushButton("👁 세션 보기 / 숨기기")
        self.session_button.setFixedHeight(34)
        self.session_button.setProperty("variant", "subtle")
        self.session_button.clicked.connect(self._toggle_session_visibility)
        layout.addWidget(self.session_button)

        layout.addStretch(1)
        self.status_label = QLabel(f"격리 저장소 · {self._storage.app_root}")
        self.status_label.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        layout.addWidget(self.status_label)
        return bar

    def _connect_session_transport(self) -> None:
        runtime = self._runtime
        if runtime is None:
            return
        try:
            adapter = runtime.channel_registry.get(ChannelCode.BUNJANG, "default")
            transport = adapter.transport
        except Exception:
            return
        self._session_transport = transport
        if hasattr(transport, "attention_callback"):
            transport.attention_callback = self.session_attention.emit

    def _login_bunjang(self) -> None:
        runtime = self._runtime
        if runtime is None:
            self.status_label.setText("번개장터 로그인 서비스가 연결되지 않았습니다.")
            return
        try:
            result = runtime.open_channel_login(ChannelCode.BUNJANG.value, "default")
        except Exception as exc:
            self.status_label.setText(
                f"로그인 창 열기 실패 · {type(exc).__name__}: {exc}"
            )
            return
        self.status_label.setText(str(result))
        self._set_session_visible(True)

    def _toggle_session_visibility(self) -> None:
        transport = self._session_transport
        if transport is None:
            self.status_label.setText("번개장터 세션이 연결되지 않았습니다.")
            return
        try:
            if self._session_visible:
                transport.send_to_background()  # type: ignore[attr-defined]
            else:
                transport.bring_to_foreground()  # type: ignore[attr-defined]
        except Exception as exc:
            self.status_label.setText(f"세션 창 전환 실패 · {exc}")
            return
        self._set_session_visible(not self._session_visible)

    def _set_session_visible(self, visible: bool) -> None:
        self._session_visible = visible
        self.session_button.setText(
            "👁 세션 숨기기" if visible else "👁 세션 보기 / 숨기기"
        )

    def _on_session_attention(self, message: str) -> None:
        self._set_session_visible(True)
        self.status_label.setText(str(message))

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._shutdown_command is not None:
            try:
                self._shutdown_command()
            except Exception as exc:
                self.status_label.setText(f"안전 종료 확인 필요 · {exc}")
                event.ignore()
                return
        else:
            self._db.close()
        super().closeEvent(event)


def main(argv: Sequence[str] | None = None) -> int:
    """Launch the isolated Damine Bunjang uploader."""
    del argv
    configure_damine_environment()
    storage = StorageConfig.load()
    seed_studio_backgrounds(storage)
    runtime = build_runtime(storage)
    _force_damine_studio_preferences(runtime)
    application: QApplication = QApplication.instance() or QApplication(
        list(sys.argv[:1])
    )
    application.setStyleSheet(DARK_MONOCHROME_QSS)
    window = DamineUploaderWindow(
        runtime.db,
        runtime=runtime,
        storage=storage,
    )
    window.show()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
