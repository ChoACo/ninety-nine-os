"""Channel login, API credential, and storage settings for the HUD."""

from __future__ import annotations

import json
import secrets
import threading
import webbrowser
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

from PyQt6.QtCore import Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QImage, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from nnos.config.paths import StorageConfig
from nnos.config.secure_store import SecureStore
from nnos.gpu.studio.vton_catvton import default_vton_templates_dir
from nnos.hub.api_server import detect_lan_ipv4
from nnos.hub.embedded_bridge import DEFAULT_MOBILE_WEB_PORT
from nnos.hub.sync_client import _HUB_CLIENT_UA, RemoteHubSyncClient
from nnos.hud.widgets.design_system import (
    PAGE_MARGINS,
    SECTION_SPACING,
    make_page_header,
    style_surface_card,
)
from nnos.hud.widgets.mini_hud_overlay import (
    DEFAULT_HUD_OPACITY_PCT,
    MAX_HUD_OPACITY_PCT,
    MIN_HUD_OPACITY_PCT,
    clamp_hud_opacity_pct,
)

LoginCommand = Callable[[str, str], str]
LedgerResetCommand = Callable[[], dict[str, int]]
AiCacheClearCommand = Callable[[], dict[str, int]]

_CHANNELS = (
    ("bunjang", "default", "번개장터 로그인"),
    ("band", "default", "네이버밴드 계정 1 로그인"),
    ("band", "slot2", "네이버밴드 계정 2 로그인"),
)


class SettingsView(QWidget):
    """DPAPI-backed API key and dedicated channel-login controls."""

    status_message = pyqtSignal(str, arguments=())
    api_key_saved = pyqtSignal(str, arguments=())
    remote_hub_config_changed = pyqtSignal()
    remote_hub_sync_requested = pyqtSignal()
    _remote_update_done = pyqtSignal(str)
    _remote_connect_done = pyqtSignal(bool, str)
    fal_api_key_saved = pyqtSignal(str, arguments=())
    inventory_ledger_reset = pyqtSignal(object, arguments=())
    bunjang_recovery_requested = pyqtSignal(str, arguments=())
    bunjang_live_crawl_requested = pyqtSignal()
    band_ledger_import_requested = pyqtSignal()
    studio_settings_saved = pyqtSignal(object, arguments=())
    chrome_background_changed = pyqtSignal(bool)
    hud_opacity_changed = pyqtSignal(int)
    db_backup_requested = pyqtSignal(bool)

    def __init__(
        self,
        storage: StorageConfig,
        secure_store: SecureStore,
        parent: QWidget | None = None,
        *,
        login_command: LoginCommand | None = None,
        reset_ledger_command: LedgerResetCommand | None = None,
        clear_ai_cache_command: AiCacheClearCommand | None = None,
        show_vton_controls: bool = False,
        store_id: str = "ninety_nine",
        defer_login_status: bool = False,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._storage = storage
        self._secure_store = secure_store
        self._login_command = login_command
        self._reset_ledger_command = reset_ledger_command
        self._clear_ai_cache_command = clear_ai_cache_command
        self._store_id = store_id
        self._login_status_loaded = not defer_login_status
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        root = QVBoxLayout(content)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(SECTION_SPACING)
        root.addWidget(make_page_header("설정"))
        outer.addWidget(self.scroll_area)
        self.scroll_area.setWidget(content)

        key_card = QFrame()
        key_card.setObjectName("card")
        style_surface_card(key_card)
        key_layout = QVBoxLayout(key_card)
        key_layout.addWidget(QLabel("OpenRouter API 키"))
        key_row = QHBoxLayout()
        self.api_key_input = QLineEdit()
        self.api_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_input.setPlaceholderText("sk-or-v1-…")
        key_row.addWidget(self.api_key_input, 1)
        save_key = QPushButton("🔒 암호화 저장")
        save_key.clicked.connect(self._save_api_key)
        key_row.addWidget(save_key)
        verify_key = QPushButton("키 확인")
        verify_key.clicked.connect(self._verify_api_key)
        key_row.addWidget(verify_key)
        key_layout.addLayout(key_row)
        self.key_status = QLabel("저장된 키 상태를 확인하세요.")
        key_layout.addWidget(self.key_status)

        self.fal_api_key_label = QLabel("fal.ai API 키 (프리미엄 착샷 전용)")
        key_layout.addWidget(self.fal_api_key_label)
        fal_key_row = QHBoxLayout()
        self.fal_api_key_input = QLineEdit()
        self.fal_api_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.fal_api_key_input.setPlaceholderText("key_id:key_secret")
        fal_key_row.addWidget(self.fal_api_key_input, 1)
        self.save_fal_key_button = QPushButton("🔒 암호화 저장")
        self.save_fal_key_button.clicked.connect(self._save_fal_api_key)
        fal_key_row.addWidget(self.save_fal_key_button)
        self.verify_fal_key_button = QPushButton("키 확인")
        self.verify_fal_key_button.clicked.connect(self._verify_fal_api_key)
        fal_key_row.addWidget(self.verify_fal_key_button)
        key_layout.addLayout(fal_key_row)
        self.fal_key_status = QLabel(
            "선택한 상품 1벌을 수동 승인할 때만 과금되는 FASHN 착샷 키입니다."
        )
        key_layout.addWidget(self.fal_key_status)
        root.addWidget(key_card)

        login_card = QFrame()
        login_card.setObjectName("card")
        style_surface_card(login_card)
        login_layout = QVBoxLayout(login_card)
        login_header = QHBoxLayout()
        login_header.addWidget(QLabel("채널별 전용 Chrome 로그인"), 1)
        self.refresh_login_status_button = QPushButton("🔄 로그인 상태 새로고침")
        self.refresh_login_status_button.clicked.connect(self._refresh_login_statuses)
        login_header.addWidget(self.refresh_login_status_button)
        login_layout.addLayout(login_header)
        self.login_status: dict[tuple[str, str], QLabel] = {}
        for channel, account, label in _CHANNELS:
            row = QHBoxLayout()
            button = QPushButton(label)
            button.clicked.connect(
                lambda _checked=False, code=channel, slot=account: self._login(code, slot)
            )
            row.addWidget(button)
            status = QLabel(
                "확인 대기 중"
                if defer_login_status
                else self._initial_login_status(channel, account)
            )
            self.login_status[(channel, account)] = status
            row.addWidget(status, 1)
            login_layout.addLayout(row)
        self.chrome_background_checkbox = QCheckBox(
            "크롬 백그라운드(창 숨김) 실행 · 로그인 버튼 클릭 시에는 창 표시"
        )
        self.chrome_background_checkbox.setChecked(
            self._secure_store.get("chrome_background_mode") == "true"
        )
        self.chrome_background_checkbox.toggled.connect(self._save_chrome_background_mode)
        login_layout.addWidget(self.chrome_background_checkbox)
        root.addWidget(login_card)

        hud_card = QFrame()
        hud_card.setObjectName("card")
        style_surface_card(hud_card)
        hud_layout = QVBoxLayout(hud_card)
        hud_layout.addWidget(QLabel("미니 HUD 설정"))
        hud_opacity_row = QHBoxLayout()
        hud_opacity_row.addWidget(QLabel("HUD 투명도"))
        self.hud_opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.hud_opacity_slider.setRange(MIN_HUD_OPACITY_PCT, MAX_HUD_OPACITY_PCT)
        self.hud_opacity_slider.setSingleStep(5)
        self.hud_opacity_slider.setPageStep(10)
        initial_hud_opacity = self.get_hud_opacity_percent()
        self.hud_opacity_slider.setValue(initial_hud_opacity)
        self.hud_opacity_slider.valueChanged.connect(self._save_hud_opacity_percent)
        hud_opacity_row.addWidget(self.hud_opacity_slider, 1)
        self.hud_opacity_value_label = QLabel(f"{initial_hud_opacity}%")
        self.hud_opacity_value_label.setMinimumWidth(42)
        self.hud_opacity_value_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        hud_opacity_row.addWidget(self.hud_opacity_value_label)
        hud_layout.addLayout(hud_opacity_row)
        hud_hint = QLabel(
            "30%(투명) ~ 100%(불투명) · 슬라이더 조절 시 미니 HUD에 즉시 반영됩니다."
        )
        hud_hint.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        hud_layout.addWidget(hud_hint)
        root.addWidget(hud_card)

        mobile_card = QFrame()
        mobile_card.setObjectName("card")
        style_surface_card(mobile_card)
        mobile_layout = QVBoxLayout(mobile_card)
        mobile_header = QHBoxLayout()
        mobile_header.addWidget(QLabel("모바일 관제 웹 (PWA) 연결"), 1)
        self.mobile_web_status_badge = QLabel("대기")
        self.mobile_web_status_badge.setStyleSheet(
            "color: #10B981; font-weight: 700; font-size: 12px;"
        )
        mobile_header.addWidget(self.mobile_web_status_badge)
        mobile_layout.addLayout(mobile_header)

        self.mobile_web_enabled_checkbox = QCheckBox(
            "메인 PC OS 실행 시 내장 모바일 웹 서버 자동 가동 (재시작 시 반영)"
        )
        self.mobile_web_enabled_checkbox.setChecked(
            self._secure_store.get("mobile_web_enabled") != "false"
        )
        self.mobile_web_enabled_checkbox.toggled.connect(self._save_mobile_web_enabled)
        mobile_layout.addWidget(self.mobile_web_enabled_checkbox)

        mobile_form = QFormLayout()
        self.mobile_web_port_input = QLineEdit()
        self.mobile_web_port_input.setPlaceholderText(str(DEFAULT_MOBILE_WEB_PORT))
        self.mobile_web_port_input.setMaximumWidth(120)
        stored_port = str(self._secure_store.get("mobile_web_port") or "").strip()
        self.mobile_web_port_input.setText(stored_port or str(DEFAULT_MOBILE_WEB_PORT))
        mobile_form.addRow("로컬 포트", self.mobile_web_port_input)

        self.mobile_web_public_url_input = QLineEdit()
        self.mobile_web_public_url_input.setPlaceholderText(
            "예: https://os.ninety-nine-vintage.store (Cloudflare Tunnel 사용 시)"
        )
        self.mobile_web_public_url_input.setText(
            str(self._secure_store.get("mobile_web_public_url") or "").strip()
        )
        mobile_form.addRow("외부 도메인 (선택)", self.mobile_web_public_url_input)

        self.mobile_web_lan_label = QLabel("")
        self.mobile_web_lan_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        mobile_form.addRow("내부 Wi-Fi 주소", self.mobile_web_lan_label)

        token_row = QHBoxLayout()
        self.mobile_web_token_input = QLineEdit()
        self.mobile_web_token_input.setReadOnly(True)
        self.mobile_web_token_input.setEchoMode(QLineEdit.EchoMode.Password)
        token_row.addWidget(self.mobile_web_token_input, 1)
        self.mobile_web_toggle_token_button = QPushButton("보기")
        self.mobile_web_toggle_token_button.clicked.connect(self._toggle_mobile_web_token)
        token_row.addWidget(self.mobile_web_toggle_token_button)
        self.mobile_web_copy_token_button = QPushButton("토큰 복사")
        self.mobile_web_copy_token_button.clicked.connect(self._copy_mobile_web_token)
        token_row.addWidget(self.mobile_web_copy_token_button)
        self.mobile_web_rotate_token_button = QPushButton("재발급")
        self.mobile_web_rotate_token_button.clicked.connect(self._rotate_mobile_web_token)
        token_row.addWidget(self.mobile_web_rotate_token_button)
        mobile_form.addRow("접속 토큰", token_row)
        mobile_layout.addLayout(mobile_form)

        mobile_btn_row = QHBoxLayout()
        self.mobile_web_save_button = QPushButton("포트 · 도메인 저장")
        self.mobile_web_save_button.clicked.connect(self._save_mobile_web_config)
        mobile_btn_row.addWidget(self.mobile_web_save_button)
        self.mobile_web_copy_link_button = QPushButton("🔗 1클릭 페어링 링크 복사")
        self.mobile_web_copy_link_button.clicked.connect(self._copy_mobile_pairing_url)
        mobile_btn_row.addWidget(self.mobile_web_copy_link_button)
        self.mobile_web_open_button = QPushButton("🌐 브라우저 열기")
        self.mobile_web_open_button.clicked.connect(self._open_mobile_web_browser)
        mobile_btn_row.addWidget(self.mobile_web_open_button)
        mobile_layout.addLayout(mobile_btn_row)

        qr_row = QHBoxLayout()
        self.mobile_web_qr_label = QLabel()
        self.mobile_web_qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mobile_web_qr_label.setMinimumSize(136, 136)
        self.mobile_web_qr_label.setMaximumSize(156, 156)
        self.mobile_web_qr_label.setStyleSheet(
            "background: #111827; border: 1px solid #374151; border-radius: 10px; "
            "color: #9CA3AF; font-size: 11px; padding: 6px;"
        )
        self.mobile_web_qr_label.setWordWrap(True)
        qr_row.addWidget(self.mobile_web_qr_label)
        qr_hint = QLabel(
            "스마트폰 카메라로 QR을 스캔하거나 '1클릭 페어링 링크 복사'를 폰으로 보내 열면\n"
            "토큰이 자동 입력·저장됩니다. 브라우저 메뉴에서 '홈 화면에 추가'하면 앱처럼 동작합니다."
        )
        qr_hint.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        qr_hint.setWordWrap(True)
        qr_row.addWidget(qr_hint, 1)
        mobile_layout.addLayout(qr_row)
        root.addWidget(mobile_card)

        remote_card = QFrame()
        remote_card.setObjectName("card")
        style_surface_card(remote_card)
        remote_layout = QVBoxLayout(remote_card)
        remote_header = QHBoxLayout()
        remote_header.addWidget(QLabel("24시간 원격 서버 (노트북) 실시간 양방향 동기화"), 1)
        self.remote_hub_status_badge = QLabel("○ 미연결")
        self.remote_hub_status_badge.setStyleSheet(
            "color: #9CA3AF; font-weight: 700; font-size: 12px;"
        )
        remote_header.addWidget(self.remote_hub_status_badge)
        remote_layout.addLayout(remote_header)

        self.remote_hub_enabled_checkbox = QCheckBox(
            "24시간 원격 서버(노트북) 실시간 양방향 동기화 사용 (메인 PC 작업 즉시 반영 + QR 연동)"
        )
        self.remote_hub_enabled_checkbox.setChecked(
            self._secure_store.get("remote_hub_enabled") == "true"
        )
        remote_layout.addWidget(self.remote_hub_enabled_checkbox)

        remote_form = QFormLayout()
        self.remote_hub_url_input = QLineEdit()
        self.remote_hub_url_input.setPlaceholderText(
            "예: https://os.ninety-nine-vintage.store 또는 http://192.168.219.105:8799"
        )
        stored_remote_url = str(
            self._secure_store.get("remote_hub_url")
            or self._secure_store.get("mobile_web_public_url")
            or ""
        ).strip()
        self.remote_hub_url_input.setText(stored_remote_url)
        remote_form.addRow("원격 서버 주소", self.remote_hub_url_input)

        remote_token_row = QHBoxLayout()
        self.remote_hub_token_input = QLineEdit()
        self.remote_hub_token_input.setPlaceholderText("노트북 서버 Mobile Pairing Token 입력")
        self.remote_hub_token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.remote_hub_token_input.setText(
            str(self._secure_store.get("remote_hub_token") or "").strip()
        )
        remote_token_row.addWidget(self.remote_hub_token_input, 1)
        self.remote_hub_toggle_token_button = QPushButton("보기")
        self.remote_hub_toggle_token_button.clicked.connect(self._toggle_remote_hub_token)
        remote_token_row.addWidget(self.remote_hub_toggle_token_button)
        remote_form.addRow("원격 서버 토큰", remote_token_row)
        remote_layout.addLayout(remote_form)

        remote_btn_row = QHBoxLayout()
        self.remote_hub_connect_button = QPushButton("저장 및 즉시 연결")
        self.remote_hub_connect_button.clicked.connect(self._save_and_connect_remote_hub)
        remote_btn_row.addWidget(self.remote_hub_connect_button)
        self.remote_hub_sync_now_button = QPushButton("지금 양방향 동기화")
        self.remote_hub_sync_now_button.clicked.connect(self._request_remote_hub_sync_now)
        remote_btn_row.addWidget(self.remote_hub_sync_now_button)
        self.remote_hub_rotate_token_button = QPushButton("원격 토큰 재발급 (QR 갱신)")
        self.remote_hub_rotate_token_button.clicked.connect(self._rotate_remote_hub_token)
        remote_btn_row.addWidget(self.remote_hub_rotate_token_button)
        self._remote_update_done.connect(self._on_remote_update_done)
        self._remote_connect_done.connect(self._on_remote_connect_done)
        self.remote_hub_update_button = QPushButton("노트북 원격 업데이트")
        self.remote_hub_update_button.clicked.connect(self._trigger_remote_hub_update)
        remote_btn_row.addWidget(self.remote_hub_update_button)
        remote_layout.addLayout(remote_btn_row)
        root.addWidget(remote_card)
        self._live_mobile_access_url: str = ""
        self.refresh_mobile_web_card()
        if (
            self._secure_store.get("remote_hub_enabled") == "true"
            and stored_remote_url
        ):
            self._probe_remote_hub_connection(
                stored_remote_url,
                str(self._secure_store.get("remote_hub_token") or "").strip(),
            )

        config_card = QFrame()
        config_card.setObjectName("card")
        style_surface_card(config_card)
        config_layout = QVBoxLayout(config_card)
        config_layout.addWidget(QLabel("네이버밴드 가격표 · 명품 브랜드"))
        form = QFormLayout()
        self.band_price_table = QPlainTextEdit()
        self.band_price_table.setPlaceholderText("밴드 고정 가격표를 줄마다 입력")
        self.band_price_table.setMinimumHeight(72)
        self.band_price_table.setMaximumHeight(90)
        form.addRow("고정 가격표", self.band_price_table)
        self.luxury_brands = QLineEdit()
        self.luxury_brands.setPlaceholderText("예: Chanel, Gucci, Prada")
        form.addRow("명품 브랜드", self.luxury_brands)
        config_layout.addLayout(form)
        save_catalog = QPushButton("가격표 · 브랜드 저장")
        save_catalog.clicked.connect(self._save_catalog_settings)
        config_layout.addWidget(save_catalog)
        self.band_price_table.setPlainText(
            self._secure_store.get("band_price_table")
        )
        self.luxury_brands.setText(self._secure_store.get("luxury_brands"))
        root.addWidget(config_card)

        studio_card = QFrame()
        studio_card.setObjectName("card")
        style_surface_card(studio_card)
        studio_layout = QFormLayout(studio_card)
        self.studio_background_combo = QComboBox()
        for label, value in (
            ("자동", "AUTO"),
            ("에디토리얼 오프화이트", "EDITORIAL_OFFWHITE"),
            ("소프트 쿨그레이", "SOFT_COOL_GRAY"),
            ("웜스톤", "WARM_STONE"),
            ("순백", "PURE_WHITE"),
        ):
            self.studio_background_combo.addItem(label, value)
        stored_preset = self._secure_store.get("studio_background_preset") or "AUTO"
        preset_index = self.studio_background_combo.findData(stored_preset)
        self.studio_background_combo.setCurrentIndex(max(0, preset_index))
        studio_layout.addRow("스튜디오 배경 기본값", self.studio_background_combo)
        self.studio_watermark_checkbox = QCheckBox("99 / NINETY-NINE 워터마크 표시")
        self.studio_watermark_checkbox.setChecked(
            self._secure_store.get("studio_watermark") != "false"
        )
        studio_layout.addRow("워터마크", self.studio_watermark_checkbox)
        self.save_studio_settings_button = QPushButton("스튜디오 설정 저장")
        self.save_studio_settings_button.clicked.connect(self._save_studio_settings)
        studio_layout.addRow(self.save_studio_settings_button)
        root.addWidget(studio_card)

        storage_card = QFrame()
        storage_card.setObjectName("card")
        style_surface_card(storage_card)
        storage_layout = QVBoxLayout(storage_card)
        storage_paths = QFormLayout()
        self.model_cache_path = QLabel(str(storage.model_cache_root))
        self.cold_archive_path = QLabel(str(storage.cold_archive_root))
        self.vton_templates_path = QLabel(str(default_vton_templates_dir()))
        self.model_cache_path.setTextInteractionFlags(
            self.model_cache_path.textInteractionFlags()
            | Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.cold_archive_path.setTextInteractionFlags(
            self.cold_archive_path.textInteractionFlags()
            | Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.vton_templates_path.setTextInteractionFlags(
            self.vton_templates_path.textInteractionFlags()
            | Qt.TextInteractionFlag.TextSelectableByMouse
        )
        storage_paths.addRow("AI 모델 저장 경로", self.model_cache_path)
        storage_paths.addRow("장기 보관 경로", self.cold_archive_path)
        self.vton_templates_label = QLabel("vton_templates")
        storage_paths.addRow(self.vton_templates_label, self.vton_templates_path)
        storage_layout.addLayout(storage_paths)
        self.open_vton_templates_button = QPushButton("📁 착샷 모델 폴더 열기")
        self.open_vton_templates_button.clicked.connect(self._open_vton_templates)
        storage_layout.addWidget(self.open_vton_templates_button)
        root.addWidget(storage_card)

        backup_card = QFrame()
        backup_card.setObjectName("card")
        style_surface_card(backup_card)
        backup_layout = QVBoxLayout(backup_card)
        backup_layout.addWidget(QLabel("원장 DB 자동 백업 (Google Drive)"))
        self.db_backup_enabled_checkbox = QCheckBox("일일 자동 백업 사용")
        self.db_backup_enabled_checkbox.setChecked(
            self._secure_store.get("db_backup_enabled") != "false"
        )
        self.db_backup_enabled_checkbox.toggled.connect(self._save_db_backup_enabled)
        backup_layout.addWidget(self.db_backup_enabled_checkbox)
        backup_folder_row = QHBoxLayout()
        self.db_backup_dir_input = QLineEdit(self._secure_store.get("db_backup_dir"))
        self.db_backup_dir_input.setPlaceholderText(
            "Google Drive 동기화 폴더 · 비우면 로컬 backups/ 사용"
        )
        self.db_backup_dir_input.editingFinished.connect(self._save_db_backup_dir)
        backup_folder_row.addWidget(self.db_backup_dir_input, 1)
        self.db_backup_browse_button = QPushButton("폴더 선택")
        self.db_backup_browse_button.clicked.connect(self._choose_db_backup_folder)
        backup_folder_row.addWidget(self.db_backup_browse_button)
        backup_layout.addLayout(backup_folder_row)
        self.db_backup_status_label = QLabel()
        self.db_backup_status_label.setWordWrap(True)
        self.db_backup_status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        last_backup = self._secure_store.get(f"db_backup_last_run_{self._store_id}")
        if last_backup:
            timestamp, separator, backup_path = last_backup.partition("|")
            normalized_path = backup_path.replace("/", "\\").casefold()
            destination = (
                "로컬 폴백" if "\\backups\\" in normalized_path else "Google Drive"
            )
            detail = f"\n{destination} · {backup_path}" if separator else ""
            self.db_backup_status_label.setText(f"마지막 백업: {timestamp}{detail}")
        else:
            self.db_backup_status_label.setText("마지막 백업 기록이 없습니다.")
        backup_layout.addWidget(self.db_backup_status_label)
        backup_btn_row = QHBoxLayout()
        backup_btn_row.setSpacing(8)
        self.db_backup_now_button = QPushButton("지금 즉시 백업")
        self.db_backup_now_button.clicked.connect(
            lambda: self.db_backup_requested.emit(True)
        )
        self.db_health_check_button = QPushButton("🔍 원장 DB 무결성·WAL 진단")
        self.db_health_check_button.setToolTip(
            "SQLite WAL 무결성(quick_check), 외래키 정합성(foreign_key_check), "
            "WAL 용량을 점검합니다."
        )
        self.db_health_check_button.clicked.connect(self._run_db_health_check)
        backup_btn_row.addWidget(self.db_backup_now_button)
        backup_btn_row.addWidget(self.db_health_check_button)
        backup_layout.addLayout(backup_btn_row)
        self.db_health_status_label = QLabel("")
        self.db_health_status_label.setWordWrap(True)
        backup_layout.addWidget(self.db_health_status_label)
        root.addWidget(backup_card)

        data_card = QFrame()
        data_card.setObjectName("card")
        style_surface_card(data_card)
        data_layout = QVBoxLayout(data_card)
        data_layout.addWidget(QLabel("데이터 유틸리티"))
        self.bunjang_live_crawl_button = QPushButton(
            "🌐 번장 프로샵 전체 원장 새로 긁어오기 (백업 생성)"
        )
        self.bunjang_live_crawl_button.setProperty("variant", "primary")
        self.bunjang_live_crawl_button.setToolTip(
            "현재 번개장터 프로샵의 판매중·숨김 상품과 사진·설명문을 긁어와 "
            "새 백업 폴더를 만들고 원장에 등록합니다."
        )
        self.bunjang_live_crawl_button.clicked.connect(
            self.bunjang_live_crawl_requested.emit
        )
        data_layout.addWidget(self.bunjang_live_crawl_button)
        self.band_ledger_import_button = QPushButton(
            "🟢 네이버밴드 30일 원장 불러오기 (1급 연결)"
        )
        self.band_ledger_import_button.setToolTip(
            "최근 30일간 내 네이버밴드 게시글과 댓글·낙찰 내역을 읽어와 "
            "OS 원장과 1:1 채널 연결을 구축합니다."
        )
        self.band_ledger_import_button.clicked.connect(
            self.band_ledger_import_requested.emit
        )
        data_layout.addWidget(self.band_ledger_import_button)
        self.bunjang_recovery_button = QPushButton("📥 번개 원장 1:1 불러오기 (로컬 폴더)")
        self.bunjang_recovery_button.setToolTip("기존 번개 사진 복구 폴더를 원장에 1회 연결합니다.")
        self.bunjang_recovery_button.clicked.connect(self._choose_bunjang_recovery_folder)
        data_layout.addWidget(self.bunjang_recovery_button)
        data_layout.addWidget(
            QLabel(
                "상품 목록·리스팅·출고 큐·예외 승인함만 초기화합니다. "
                "API 키, Chrome 로그인 세션, 원본 사진 파일은 유지됩니다."
            )
        )
        root.addWidget(data_card)

        danger_card = QFrame()
        danger_card.setObjectName("dangerZone")
        danger_card.setProperty("role", "dangerCard")
        danger_layout = QVBoxLayout(danger_card)
        danger_layout.addWidget(QLabel("위험 구역 · 실행 후 복구할 수 없습니다"))
        self.clear_ai_caches_button = QPushButton("🧹 전체 AI 캐시 초기화")
        self.clear_ai_caches_button.setProperty("variant", "danger")
        self.clear_ai_caches_button.clicked.connect(self._clear_ai_caches)
        danger_layout.addWidget(self.clear_ai_caches_button)
        self.reset_inventory_button = QPushButton("🧹 상품 원장 전체 초기화")
        self.reset_inventory_button.setProperty("variant", "danger")
        self.reset_inventory_button.clicked.connect(self._reset_inventory_ledger)
        danger_layout.addWidget(self.reset_inventory_button)
        root.addWidget(danger_card)
        root.addStretch(1)
        if not show_vton_controls:
            # Keep the dormant premium try-on widgets and their signals intact
            # for callers that opt in, but focus the default settings screen on
            # OpenRouter and channel logins.
            for widget in (
                self.fal_api_key_label,
                self.fal_api_key_input,
                self.save_fal_key_button,
                self.verify_fal_key_button,
                self.fal_key_status,
                self.vton_templates_label,
                self.vton_templates_path,
                self.open_vton_templates_button,
            ):
                widget.setVisible(False)
        for button in self.findChildren(QPushButton):
            button.setMinimumHeight(34)

    def _choose_bunjang_recovery_folder(self) -> None:
        default_folder = Path.home() / "Desktop" / "bunjang_photo_recovery"
        folder = QFileDialog.getExistingDirectory(
            self,
            "번개장터 복구 폴더 불러오기",
            str(default_folder),
        )
        if folder:
            self.bunjang_recovery_requested.emit(folder)

    def _choose_db_backup_folder(self) -> None:
        current = self.db_backup_dir_input.text().strip()
        default_folder = current or str(Path.home())
        folder = QFileDialog.getExistingDirectory(
            self,
            "Google Drive 백업 폴더 선택",
            default_folder,
        )
        if folder:
            self.db_backup_dir_input.setText(folder)
            self._save_db_backup_dir()

    def _save_db_backup_enabled(self, enabled: bool) -> None:
        try:
            self._secure_store.set("db_backup_enabled", "true" if enabled else "false")
        except Exception as exc:
            self.status_message.emit(f"백업 설정 저장 실패: {type(exc).__name__}: {exc}")

    def _save_db_backup_dir(self) -> None:
        value = self.db_backup_dir_input.text().strip()
        try:
            self._secure_store.set("db_backup_dir", value)
            self.status_message.emit(
                "Google Drive 백업 폴더를 저장했습니다."
                if value
                else "백업 폴더를 비웠습니다. 로컬 backups/에 저장합니다."
            )
        except Exception as exc:
            self.status_message.emit(f"백업 폴더 저장 실패: {type(exc).__name__}: {exc}")

    def _run_db_health_check(self) -> dict[str, object]:
        from nnos.ledger.connection import LedgerDatabase

        db_path = self._storage.ledger_db_path
        if not db_path.is_file():
            msg = "원장 DB 파일이 아직 생성되지 않았습니다."
            self.db_health_status_label.setText(msg)
            self.status_message.emit(msg)
            return {"healthy": False, "error": "missing"}
        db = LedgerDatabase(db_path, auto_migrate=False)
        try:
            report = db.diagnose_health()
        finally:
            db.close()
        db_mb = int(report["db_size_bytes"]) / (1024 * 1024)
        wal_kb = int(report["wal_size_bytes"]) / 1024
        status_icon = "✅ 정상" if report["healthy"] else "⚠️ 점검 필요"
        summary = (
            f"{status_icon} · WAL={report['journal_mode']} · "
            f"FK위반={report['foreign_key_violations']}건 · "
            f"스키마={report['migration_count']}단계 · "
            f"SKU={report['sku_count']}건 · "
            f"DB {db_mb:.2f}MB / WAL {wal_kb:.1f}KB"
        )
        self.db_health_status_label.setText(summary)
        self.status_message.emit(f"DB 무결성 진단 완료: {summary}")
        return report

    def set_db_backup_status(self, message: str) -> None:
        """Update the visible result of an automatic or manual backup."""
        self.db_backup_status_label.setText(message)

    def _reset_inventory_ledger(self) -> None:
        if self._reset_ledger_command is None:
            self.status_message.emit("상품 원장 초기화 서비스가 연결되지 않았습니다.")
            return
        answer = QMessageBox.question(
            self,
            "상품 원장 전체 초기화",
            "상품 목록·리스팅·출고 큐·예외 승인함을 모두 초기화합니다.\n"
            "API 키, Chrome 로그인 세션, 원본 사진 파일은 유지됩니다.\n\n"
            "계속하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            counts = self._reset_ledger_command()
            self.inventory_ledger_reset.emit(counts)
            self.status_message.emit("상품 원장을 초기화했습니다.")
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _clear_ai_caches(self) -> None:
        if self._clear_ai_cache_command is None:
            self.status_message.emit("AI 캐시 초기화 서비스가 연결되지 않았습니다.")
            return
        answer = QMessageBox.question(
            self,
            "전체 AI 캐시 초기화",
            "상품 분석·비교 매물 검수·웹 시세 앵커 캐시를 모두 삭제합니다.\n"
            "다음 분석에서는 AI 호출이 다시 발생할 수 있습니다.\n\n"
            "계속하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            counts = self._clear_ai_cache_command()
            total = sum(max(0, count) for count in counts.values())
            details = " · ".join(f"{name}: {count:,}건" for name, count in counts.items())
            message = f"전체 AI 캐시 초기화 완료 · 총 {total:,}건"
            if details:
                message += f" ({details})"
            self.status_message.emit(message)
            QMessageBox.information(self, "AI 캐시 초기화 완료", message)
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _open_vton_templates(self) -> None:
        directory = default_vton_templates_dir()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
                raise OSError("파일 탐색기를 열 수 없습니다.")
            self.status_message.emit(f"착샷 모델 폴더를 열었습니다: {directory}")
        except OSError as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _save_api_key(self) -> None:
        value = self.api_key_input.text().strip()
        try:
            self._secure_store.set("openrouter_api_key", value)
            self.api_key_input.clear()
            self.key_status.setText(
                "DPAPI 암호화 저장 완료." if value else "저장된 키를 삭제했습니다."
            )
            self.api_key_saved.emit(value)
            self.status_message.emit("OpenRouter API 키 설정이 업데이트되었습니다.")
        except Exception as exc:
            self.key_status.setText(f"{type(exc).__name__}: {exc}")

    def _verify_api_key(self) -> None:
        try:
            configured = bool(self._secure_store.get("openrouter_api_key"))
            self.key_status.setText(
                "키 저장 확인됨 · 값은 표시하지 않습니다."
                if configured
                else "저장된 키가 없습니다."
            )
        except Exception as exc:
            self.key_status.setText(f"{type(exc).__name__}: {exc}")

    def _save_fal_api_key(self) -> None:
        value = self.fal_api_key_input.text().strip()
        try:
            self._secure_store.set("fal_api_key", value)
            self.fal_api_key_input.clear()
            self.fal_key_status.setText(
                "DPAPI 암호화 저장 완료." if value else "저장된 키를 삭제했습니다."
            )
            self.fal_api_key_saved.emit(value)
            self.status_message.emit("fal.ai API 키 설정이 업데이트되었습니다.")
        except Exception as exc:
            self.fal_key_status.setText(f"{type(exc).__name__}: {exc}")

    def _verify_fal_api_key(self) -> None:
        try:
            configured = bool(self._secure_store.get("fal_api_key"))
            self.fal_key_status.setText(
                "키 저장 확인됨 · 프리미엄 착샷에 사용할 수 있습니다."
                if configured
                else "저장된 fal.ai 키가 없습니다."
            )
        except Exception as exc:
            self.fal_key_status.setText(f"{type(exc).__name__}: {exc}")

    def _save_catalog_settings(self) -> None:
        try:
            self._secure_store.set("band_price_table", self.band_price_table.toPlainText())
            self._secure_store.set("luxury_brands", self.luxury_brands.text().strip())
            self.status_message.emit("밴드 가격표와 명품 브랜드 목록을 저장했습니다.")
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _save_studio_settings(self) -> None:
        preferences: dict[str, object] = {
            "background_preset": str(self.studio_background_combo.currentData()),
            "watermark": self.studio_watermark_checkbox.isChecked(),
        }
        try:
            self._secure_store.set(
                "studio_background_preset", str(preferences["background_preset"])
            )
            watermark_value = "true" if preferences["watermark"] else "false"
            self._secure_store.set("studio_watermark", watermark_value)
            self.studio_settings_saved.emit(preferences)
            self.status_message.emit("스튜디오 배경과 99 워터마크 설정을 저장했습니다.")
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _initial_login_status(self, channel: str, account: str) -> str:
        if self._login_command is None:
            return "로그인 상태 확인 대기"
        try:
            return self._login_command(channel, f"status:{account}")
        except Exception:
            return "연결 안 됨"

    def _remote_hub_credentials(self) -> tuple[str, str] | None:
        if self._secure_store.get("remote_hub_enabled") != "true":
            return None
        url = str(self._secure_store.get("remote_hub_url") or "").strip().rstrip("/")
        token = str(self._secure_store.get("remote_hub_token") or "").strip()
        if not url or not token:
            return None
        return url, token

    def _fetch_remote_login_statuses(
        self, hub_url: str, hub_token: str
    ) -> dict[tuple[str, str], str] | None:
        req = Request(
            f"{hub_url}/api/hub/sessions/health",
            headers={
                "Authorization": f"Bearer {hub_token}",
                "User-Agent": _HUB_CLIENT_UA,
                "X-NNOS-Client": "desktop-os",
            },
            method="GET",
        )
        try:
            with urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None
        sessions = data.get("sessions") if isinstance(data, dict) else None
        if not isinstance(sessions, list):
            return None
        out: dict[tuple[str, str], str] = {}
        for item in sessions:
            if not isinstance(item, dict):
                continue
            if str(item.get("store_id") or "") != str(self._store_id or ""):
                continue
            ch = str(item.get("channel") or "")
            acc = str(item.get("account_id") or "default")
            if item.get("busy"):
                txt = "서버 작업 중 (로그인 유지)"
            elif item.get("logged_in"):
                txt = "서버 로그인됨"
                if "permission_tab_ready" in item:
                    perm_txt = (
                        " · 마감탭 정상"
                        if item.get("permission_tab_ready")
                        else " · 마감탭 복구대기"
                    )
                    txt += perm_txt
            else:
                txt = "서버 로그인 필요"
            out[(ch, acc)] = txt
        return out or None

    def collect_login_statuses(self) -> dict[tuple[str, str], str]:
        """Query all channel login statuses (Server PC Hub first when remote hub is enabled)."""
        creds = self._remote_hub_credentials()
        if creds is not None:
            remote = self._fetch_remote_login_statuses(creds[0], creds[1])
            if remote is not None:
                return {
                    (channel, account): remote.get((channel, account), "서버 상태 미확인")
                    for channel, account, _label in _CHANNELS
                }
        return {
            (channel, account): self._initial_login_status(channel, account)
            for channel, account, _label in _CHANNELS
        }

    def apply_login_statuses(self, statuses: dict[tuple[str, str], str]) -> None:
        """Apply collected login statuses onto the SettingsView labels."""
        self._login_status_loaded = True
        for key, text in statuses.items():
            label = self.login_status.get(key)
            if label is not None:
                label.setText(text)

    def showEvent(self, event: object) -> None:
        super().showEvent(event)  # type: ignore[arg-type]
        if any(lbl.text() == "확인 대기 중" for lbl in self.login_status.values()):
            try:
                self.apply_login_statuses(self.collect_login_statuses())
            except Exception:
                pass

    def _refresh_login_statuses(self, *_args: object) -> None:
        self.refresh_login_status_button.setEnabled(False)
        try:
            self.apply_login_statuses(self.collect_login_statuses())
            ts = datetime.now().strftime("%H:%M:%S")
            self.status_message.emit(f"채널 로그인 상태 새로고침 완료 ({ts})")
        finally:
            self.refresh_login_status_button.setEnabled(True)

    def _save_chrome_background_mode(self, enabled: bool) -> None:
        try:
            self._secure_store.set("chrome_background_mode", "true" if enabled else "false")
            self.chrome_background_changed.emit(enabled)
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def get_hud_opacity_percent(self) -> int:
        raw = str(self._secure_store.get("mini_hud_opacity_pct") or "").strip()
        try:
            return clamp_hud_opacity_pct(int(raw)) if raw else DEFAULT_HUD_OPACITY_PCT
        except (TypeError, ValueError):
            return DEFAULT_HUD_OPACITY_PCT

    def set_hud_opacity_percent(self, percent: int) -> None:
        clamped = clamp_hud_opacity_pct(percent)
        self.hud_opacity_slider.blockSignals(True)
        try:
            self.hud_opacity_slider.setValue(clamped)
        finally:
            self.hud_opacity_slider.blockSignals(False)
        self.hud_opacity_value_label.setText(f"{clamped}%")

    def _save_hud_opacity_percent(self, value: int) -> None:
        clamped = clamp_hud_opacity_pct(value)
        self.hud_opacity_value_label.setText(f"{clamped}%")
        try:
            self._secure_store.set("mini_hud_opacity_pct", str(clamped))
            self.hud_opacity_changed.emit(clamped)
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _login(self, channel: str, account: str) -> None:
        status = self.login_status[(channel, account)]
        creds = self._remote_hub_credentials()
        if creds is not None:
            hub_url, hub_token = creds
            status.setText("서버 PC 원격 Chrome 로그인 연결 중…")
            try:
                payload = json.dumps(
                    {
                        "store_id": self._store_id,
                        "channel": channel,
                        "account_id": account,
                    }
                ).encode("utf-8")
                req = Request(
                    f"{hub_url}/api/hub/remote-login/start",
                    data=payload,
                    headers={
                        "Authorization": f"Bearer {hub_token}",
                        "Content-Type": "application/json",
                        "User-Agent": _HUB_CLIENT_UA,
                        "X-NNOS-Client": "desktop-os",
                    },
                    method="POST",
                )
                with urlopen(req, timeout=25) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                sid = str(res.get("session_id") or "").strip()
                viewer_url = (
                    f"{hub_url}/admin/remote-login"
                    f"?session_id={quote(sid, safe='')}&token={quote(hub_token, safe='')}"
                )
                webbrowser.open(viewer_url)
                status.setText("서버 원격 로그인 창 열림 (브라우저에서 로그인 후 완료 클릭)")
                self.status_message.emit(
                    f"서버 원격 로그인 시작: {self._store_id}/{channel}/{account}"
                )
                return
            except Exception as exc:
                status.setText(f"서버 원격 로그인 실패: {exc}")
                self.status_message.emit(status.text())
                return

        status.setText("Chrome 로그인 창 여는 중…")
        if self._login_command is None:
            status.setText("로그인 서비스가 연결되지 않았습니다.")
            return
        try:
            result = self._login_command(channel, account)
            status.setText(result)
            self.status_message.emit(f"{channel}/{account}: {result}")
        except Exception as exc:
            status.setText(f"{type(exc).__name__}: {exc}")
            self.status_message.emit(status.text())

    def build_mobile_pairing_url(self) -> str:
        """Return the preferred mobile URL (public domain if configured, else LAN) with token."""
        remote_on = self._secure_store.get("remote_hub_enabled") == "true"
        remote_url = str(self._secure_store.get("remote_hub_url") or "").strip().rstrip("/")
        remote_token = str(self._secure_store.get("remote_hub_token") or "").strip()
        public_url = str(self._secure_store.get("mobile_web_public_url") or "").strip().rstrip("/")
        if remote_on and (public_url or remote_url):
            base = public_url or remote_url
            token = remote_token or str(self._secure_store.get("mobile_web_token") or "").strip()
            return f"{base}/?token={quote(token, safe='')}" if token else base
        if public_url:
            base = public_url
        elif self._live_mobile_access_url:
            base = self._live_mobile_access_url.rstrip("/")
        else:
            raw_port = str(self._secure_store.get("mobile_web_port") or "").strip()
            port = int(raw_port) if raw_port.isdigit() else DEFAULT_MOBILE_WEB_PORT
            base = f"http://{detect_lan_ipv4()}:{port}"
        token = str(self._secure_store.get("mobile_web_token") or "").strip()
        return f"{base}/?token={quote(token, safe='')}" if token else base

    def refresh_mobile_web_card(
        self,
        *,
        access_url: str = "",
        api_token: str = "",
        running: bool | None = None,
    ) -> None:
        """Sync the Mobile Web card labels, token input, and optional QR preview."""
        if access_url:
            self._live_mobile_access_url = access_url.rstrip("/")
        if api_token:
            try:
                if not str(self._secure_store.get("mobile_web_token") or "").strip():
                    self._secure_store.set("mobile_web_token", api_token)
            except Exception:
                pass
        raw_port = str(self._secure_store.get("mobile_web_port") or "").strip()
        port = int(raw_port) if raw_port.isdigit() else DEFAULT_MOBILE_WEB_PORT
        lan_url = self._live_mobile_access_url or f"http://{detect_lan_ipv4()}:{port}"
        self.mobile_web_lan_label.setText(lan_url)
        token = api_token or str(self._secure_store.get("mobile_web_token") or "").strip()
        self.mobile_web_token_input.setText(token)
        if running is True:
            self.mobile_web_status_badge.setText("● 서버 실행 중")
            self.mobile_web_status_badge.setStyleSheet(
                "color: #10B981; font-weight: 700; font-size: 12px;"
            )
        elif running is False:
            self.mobile_web_status_badge.setText("○ 중지됨")
            self.mobile_web_status_badge.setStyleSheet(
                "color: #9CA3AF; font-weight: 700; font-size: 12px;"
            )
        self._render_mobile_qr(self.build_mobile_pairing_url())

    def _render_mobile_qr(self, url: str) -> None:
        try:
            import qrcode  # type: ignore[import-not-found]
        except Exception:
            self.mobile_web_qr_label.setPixmap(QPixmap())
            self.mobile_web_qr_label.setText(
                "QR 표시 옵션\n(pip install qrcode)\n링크 복사로 바로 접속"
            )
            return
        try:
            img = qrcode.make(url).convert("RGB")
            raw = img.tobytes("raw", "RGB")
            qimg = QImage(raw, img.width, img.height, img.width * 3, QImage.Format.Format_RGB888)
            pix = QPixmap.fromImage(qimg).scaled(
                136,
                136,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
            self.mobile_web_qr_label.setText("")
            self.mobile_web_qr_label.setPixmap(pix)
        except Exception:
            self.mobile_web_qr_label.setPixmap(QPixmap())
            self.mobile_web_qr_label.setText("QR 생성 실패\n링크 복사를 사용하세요")

    def _save_mobile_web_enabled(self, enabled: bool) -> None:
        try:
            self._secure_store.set("mobile_web_enabled", "true" if enabled else "false")
            self.status_message.emit(
                "모바일 관제 웹 서버 설정을 저장했습니다. (다음 실행부터 반영)"
            )
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _save_mobile_web_config(self) -> None:
        raw_port = self.mobile_web_port_input.text().strip()
        if not raw_port.isdigit() or not (1024 <= int(raw_port) <= 65535):
            self.status_message.emit("포트는 1024 ~ 65535 사이 숫자여야 합니다.")
            return
        public_url = self.mobile_web_public_url_input.text().strip().rstrip("/")
        if public_url and not public_url.startswith(("http://", "https://")):
            self.status_message.emit("외부 도메인은 https:// 또는 http://로 시작해야 합니다.")
            return
        try:
            self._secure_store.set("mobile_web_port", raw_port)
            self._secure_store.set("mobile_web_public_url", public_url)
            self.refresh_mobile_web_card()
            self.status_message.emit("모바일 웹 포트 및 외부 도메인 설정을 저장했습니다.")
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _toggle_mobile_web_token(self) -> None:
        is_hidden = self.mobile_web_token_input.echoMode() == QLineEdit.EchoMode.Password
        self.mobile_web_token_input.setEchoMode(
            QLineEdit.EchoMode.Normal if is_hidden else QLineEdit.EchoMode.Password
        )
        self.mobile_web_toggle_token_button.setText("숨김" if is_hidden else "보기")

    def _copy_mobile_web_token(self) -> None:
        token = self.mobile_web_token_input.text().strip()
        if not token:
            self.status_message.emit("복사할 모바일 접속 토큰이 아직 없습니다.")
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(token)
        self.status_message.emit("모바일 접속 토큰을 클립보드에 복사했습니다.")

    def _rotate_mobile_web_token(self) -> None:
        if self._secure_store.get("remote_hub_enabled") == "true":
            self._rotate_remote_hub_token()
            return
        new_token = secrets.token_urlsafe(24)
        try:
            self._secure_store.set("mobile_web_token", new_token)
            self.refresh_mobile_web_card(api_token=new_token)
            self.status_message.emit(
                "새 모바일 접속 토큰을 발급했습니다. (OS 재시작 후 새 토큰 적용)"
            )
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def set_remote_hub_status(self, connected: bool, detail: str = "") -> None:
        if connected:
            label = f"● {detail}" if detail else "● 실시간 동기화 중"
            self.remote_hub_status_badge.setText(label)
            self.remote_hub_status_badge.setStyleSheet(
                "color: #10B981; font-weight: 700; font-size: 12px;"
            )
        else:
            label = f"○ {detail}" if detail else "○ 미연결"
            self.remote_hub_status_badge.setText(label)
            self.remote_hub_status_badge.setStyleSheet(
                "color: #9CA3AF; font-weight: 700; font-size: 12px;"
            )

    def _toggle_remote_hub_token(self) -> None:
        is_hidden = self.remote_hub_token_input.echoMode() == QLineEdit.EchoMode.Password
        self.remote_hub_token_input.setEchoMode(
            QLineEdit.EchoMode.Normal if is_hidden else QLineEdit.EchoMode.Password
        )
        self.remote_hub_toggle_token_button.setText("숨김" if is_hidden else "보기")

    def _save_and_connect_remote_hub(self) -> None:
        enabled = self.remote_hub_enabled_checkbox.isChecked()
        url = self.remote_hub_url_input.text().strip().rstrip("/")
        token = self.remote_hub_token_input.text().strip()
        if enabled and (not url or not url.startswith(("http://", "https://"))):
            self.status_message.emit("원격 서버 주소는 https:// 또는 http://로 시작해야 합니다.")
            return
        try:
            self._secure_store.set("remote_hub_enabled", "true" if enabled else "false")
            self._secure_store.set("remote_hub_url", url)
            if token:
                self._secure_store.set("remote_hub_token", token)
                self._secure_store.set("mobile_web_token", token)
            self.refresh_mobile_web_card(api_token=token if enabled and token else "")
            if enabled:
                self.set_remote_hub_status(False, "연결 확인 중...")
                self.status_message.emit(
                    f"24시간 원격 서버({url}) 실시간 양방향 동기화를 시작합니다."
                )
                self._probe_remote_hub_connection(url, token)
            else:
                self.set_remote_hub_status(False, "사용 안 함")
                self.status_message.emit("24시간 원격 서버 실시간 동기화를 중지했습니다.")
            self.remote_hub_config_changed.emit()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _request_remote_hub_sync_now(self) -> None:
        self.remote_hub_sync_requested.emit()

    def _rotate_remote_hub_token(self) -> None:
        url = (
            self.remote_hub_url_input.text().strip().rstrip("/")
            or str(self._secure_store.get("remote_hub_url") or "").strip().rstrip("/")
            or str(self._secure_store.get("mobile_web_public_url") or "").strip().rstrip("/")
        )
        current_token = (
            self.remote_hub_token_input.text().strip()
            or str(self._secure_store.get("remote_hub_token") or "").strip()
        )
        if not url or not url.startswith(("http://", "https://")):
            self.status_message.emit("먼저 원격 서버 주소를 입력하고 저장하세요.")
            return
        if not current_token:
            self.status_message.emit("현재 연결된 원격 서버 토큰이 필요합니다.")
            return
        try:
            client = RemoteHubSyncClient(url, current_token, timeout_sec=10.0)
            res = client.rotate_remote_token()
            new_token = str(res.get("token") or "").strip()
            if not new_token:
                raise RuntimeError("원격 서버가 새 토큰을 반환하지 않았습니다.")
            self._secure_store.set("remote_hub_token", new_token)
            self._secure_store.set("mobile_web_token", new_token)
            self.remote_hub_token_input.setText(new_token)
            self.refresh_mobile_web_card(api_token=new_token)
            self.remote_hub_config_changed.emit()
            self.status_message.emit(
                "노트북 원격 서버 토큰을 즉시 재발급하고 QR · 페어링 링크를 갱신했습니다."
            )
        except Exception as exc:
            self.status_message.emit(f"원격 토큰 재발급 실패 ({type(exc).__name__}: {exc})")

    def _trigger_remote_hub_update(self) -> None:
        url = (
            self.remote_hub_url_input.text().strip().rstrip("/")
            or str(self._secure_store.get("remote_hub_url") or "").strip().rstrip("/")
            or str(self._secure_store.get("mobile_web_public_url") or "").strip().rstrip("/")
        )
        token = (
            self.remote_hub_token_input.text().strip()
            or str(self._secure_store.get("remote_hub_token") or "").strip()
        )
        if not url or not url.startswith(("http://", "https://")):
            self.status_message.emit("먼저 원격 서버 주소를 입력하고 저장하세요.")
            return
        if not token:
            self.status_message.emit("원격 서버 토큰이 필요합니다.")
            return
        self.remote_hub_update_button.setEnabled(False)
        self.status_message.emit("노트북 서버 원격 업데이트(git pull)를 요청했습니다...")

        def _worker() -> None:
            try:
                client = RemoteHubSyncClient(url, token, timeout_sec=60.0)
                res = client.trigger_remote_self_update()
                before = str(res.get("before_commit") or "")
                after = str(res.get("after_commit") or "")
                if res.get("updated"):
                    msg = (
                        f"노트북 서버 업데이트 완료 ({before} → {after}). "
                        "약 5초 후 새 코드로 자동 재기동됩니다."
                    )
                else:
                    msg = f"노트북 서버가 이미 최신 버전입니다 ({after or before})."
            except Exception as exc:
                msg = f"노트북 원격 업데이트 실패 ({type(exc).__name__}: {exc})"

            self._remote_update_done.emit(msg)

        threading.Thread(target=_worker, name="nnos-remote-update", daemon=True).start()

    def _probe_remote_hub_connection(self, url: str, token: str) -> None:
        def _probe() -> None:
            try:
                client = RemoteHubSyncClient(url, token, timeout_sec=8.0)
                stores = client.list_stores()
                self._remote_connect_done.emit(
                    True, f"실시간 동기화 중 ({len(stores)}개 매장)"
                )
            except Exception as exc:
                self._remote_connect_done.emit(False, f"연결 실패 ({exc})")

        threading.Thread(target=_probe, name="nnos-remote-probe", daemon=True).start()

    def _on_remote_connect_done(self, ok: bool, detail: str) -> None:
        self.set_remote_hub_status(ok, detail)
        self.status_message.emit(detail)

    def _on_remote_update_done(self, msg: str) -> None:
        self.remote_hub_update_button.setEnabled(True)
        self.status_message.emit(msg)

    def _copy_mobile_pairing_url(self) -> None:
        url = self.build_mobile_pairing_url()
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(url)
        self.status_message.emit("1클릭 모바일 페어링 링크를 복사했습니다.")

    def _open_mobile_web_browser(self) -> None:
        QDesktopServices.openUrl(QUrl(self.build_mobile_pairing_url()))
