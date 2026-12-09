"""Cashflow liquidation HUD: AI Bunjang pricing and Band reservation channeling.

The screen never blocks the UI thread for remote work: Bunjang pushes and Band
reservation batches run inside :class:`_CashflowTask` workers and report through
``task_progress`` / ``task_finished``, matching the other mission-control views.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace

from PyQt6.QtCore import QDate, Qt, QThread, QTime, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.theme import DARK_MONOCHROME_QSS, ERROR, GOLD, MUTED, SUCCESS
from nnos.ledger.connection import LedgerDatabase
from nnos.services.cashflow_service import (
    CashflowCandidate,
    CashflowPolicy,
    CashflowService,
)

ProgressReport = Callable[[int, int, str], None]
ProgressOperation = Callable[[ProgressReport], object]
ResultHandler = Callable[[object], None]

_PRESETS: tuple[tuple[str, str], ...] = (
    ("ALL_EXISTING", "전체 기존재고"),
    ("TOP20", "상위 20"),
    ("WINTER", "겨울 · 패딩"),
    ("HIGH_MAIN", "고가 · 주류"),
    ("LOW_BUNDLE", "저가 묶음"),
)
_BAND_MODES: tuple[tuple[str, str], ...] = (
    ("SHELL", "기본 2줄"),
    ("URGENT_SALE", "급매 문구"),
    ("SAFE_AUCTION", "안전 경매"),
    ("BUNDLE", "묶음 판매"),
)
_COL_CHECK = 0
_COL_SKU = 1
_COL_TITLE = 2
_COL_BRAND = 3
_COL_SIZE = 4
_COL_TIER = 5
_COL_COST = 6
_COL_WEIGHT_COST = 7
_COL_CURRENT = 8
_COL_BUNJANG = 9
_COL_BAND = 10
_COL_FLOOR = 11
_COL_PROFIT = 12
_COL_LIQUIDITY = 13
_COL_CHANNELS = 14
_COL_RATIONALE = 15


def _parse_krw(text: str) -> int | None:
    cleaned = text.replace(",", "").replace("원", "").replace("₩", "").strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def _fmt_krw(value: int) -> str:
    return f"{int(value):,}"


class _CashflowTask(QThread):
    """Run one remote/ledger batch without blocking the HUD thread."""

    progress = pyqtSignal(int, int, str, arguments=())
    completed = pyqtSignal(bool, object, arguments=())

    def __init__(self, operation: ProgressOperation, parent: QWidget) -> None:
        super().__init__(parent)
        self._operation = operation

    def run(self) -> None:
        try:
            result = self._operation(self.progress.emit)
        except Exception as exc:
            self.completed.emit(False, f"{type(exc).__name__}: {exc}")
        else:
            self.completed.emit(True, result)


class _CashflowLoadWorker(QThread):
    """Load liquidation candidates without blocking the HUD thread."""

    completed = pyqtSignal(int, bool, object, arguments=())

    def __init__(
        self,
        generation: int,
        operation: Callable[[], object],
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self._generation = generation
        self._operation = operation

    def run(self) -> None:
        try:
            result = self._operation()
        except Exception as exc:
            self.completed.emit(
                self._generation, False, f"{type(exc).__name__}: {exc}"
            )
        else:
            self.completed.emit(self._generation, True, result)


class CashflowLiquidationView(QWidget):
    """AI urgent-sale pricing plus one-click multi-channel liquidation."""

    skus_changed = pyqtSignal(object, arguments=())
    status_message = pyqtSignal(str, arguments=())
    task_progress = pyqtSignal(int, int, str, arguments=())
    task_finished = pyqtSignal(arguments=())

    def __init__(
        self,
        db: LedgerDatabase,
        runtime: object | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._db = db
        self._runtime = runtime
        self._service = CashflowService(db)
        self._candidates: list[CashflowCandidate] = []
        self._candidate_by_id: dict[str, CashflowCandidate] = {}
        self._price_overrides: dict[str, tuple[int | None, int | None]] = {}
        self._selected_ids: set[str] = set()
        self._preset = "ALL_EXISTING"
        self._updating_table = False
        self._task: _CashflowTask | None = None
        self._load_worker: _CashflowLoadWorker | None = None
        self._load_generation = 0
        self._pending_load: tuple[str, CashflowPolicy] | None = None
        self._task_handler: ResultHandler | None = None
        self._pending_band_match_candidates: list[object] | None = None
        self.setStyleSheet(DARK_MONOCHROME_QSS)
        self._build_ui()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(9)

        header = QHBoxLayout()
        title = QLabel("🔥 급매 현금화")
        title.setStyleSheet("font-size: 20px; font-weight: 800; color: #F4F5F7;")
        header.addWidget(title)
        subtitle = QLabel(
            "기존 재고만 · 신규 사입 컷오프 제외 · 최저 방어가 손실 가드 · "
            "밴드 2계정 예약 (계정당 30건)"
        )
        subtitle.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
        header.addWidget(subtitle, 1)
        self.status_label = QLabel("대기")
        self.status_label.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
        header.addWidget(self.status_label)
        root.addLayout(header)

        root.addWidget(self._build_policy_bar())
        root.addLayout(self._build_kpi_row())
        root.addLayout(self._build_preset_row())
        root.addLayout(self._build_guard_row())
        root.addWidget(self._build_band_learning_row())
        root.addWidget(self._build_table(), 1)
        root.addWidget(self._build_action_bar())

    def _build_policy_bar(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        outer = QVBoxLayout(card)
        outer.setContentsMargins(12, 8, 12, 8)
        outer.setSpacing(6)

        first = QHBoxLayout()
        first.setSpacing(8)
        first.addWidget(self._field_label("목표 현금"))
        self.target_spin = QSpinBox()
        self.target_spin.setRange(0, 50_000_000)
        self.target_spin.setSingleStep(50_000)
        self.target_spin.setValue(400_000)
        self.target_spin.setSuffix("원")
        self.target_spin.setMinimumWidth(130)
        first.addWidget(self.target_spin)

        first.addWidget(self._field_label("컷오프"))
        self.cutoff_edit = QDateEdit()
        self.cutoff_edit.setCalendarPopup(True)
        self.cutoff_edit.setDisplayFormat("yyyy-MM-dd")
        self.cutoff_edit.setDate(QDate.currentDate())
        first.addWidget(self.cutoff_edit)
        self.cutoff_guard = QCheckBox("신규 사입 제외")
        self.cutoff_guard.setChecked(True)
        first.addWidget(self.cutoff_guard)

        first.addStretch(1)
        outer.addLayout(first)

        second = QHBoxLayout()
        second.setSpacing(8)
        self.band_limit_spin = QSpinBox()
        self.band_limit_spin.setRange(1, 600)
        self.band_limit_spin.setValue(60)
        self.band_limit_spin.setPrefix("밴드 회차 한도 ")
        self.band_limit_spin.setSuffix("건 (계정당 30×2)")
        self.band_limit_spin.setMinimumWidth(260)
        second.addWidget(self.band_limit_spin)

        band_time_label = QLabel("예약 시각 (기본 10:00, 10분 단위)")
        band_time_label.setStyleSheet(f"color: {MUTED};")
        second.addWidget(band_time_label)
        self.band_time_edit = QTimeEdit()
        self.band_time_edit.setDisplayFormat("HH:mm")
        self.band_time_edit.setTime(QTime(10, 0))
        self.band_time_edit.timeChanged.connect(self._snap_band_time)
        second.addWidget(self.band_time_edit)

        second.addWidget(self._field_label("밴드 문구"))
        self.band_mode_combo = QComboBox()
        for key, label in _BAND_MODES:
            self.band_mode_combo.addItem(label, key)
        self.band_mode_combo.setMinimumWidth(110)
        second.addWidget(self.band_mode_combo)

        second.addWidget(self._field_label("경매 시작가"))
        self.auction_ratio_spin = QSpinBox()
        self.auction_ratio_spin.setRange(50, 100)
        self.auction_ratio_spin.setValue(85)
        self.auction_ratio_spin.setSuffix("%")
        second.addWidget(self.auction_ratio_spin)
        second.addStretch(1)
        outer.addLayout(second)

        third = QHBoxLayout()
        third.setSpacing(8)
        self.band_mainstream_cap_spin = QSpinBox()
        self.band_mainstream_cap_spin.setRange(0, 1_000_000)
        self.band_mainstream_cap_spin.setSingleStep(1_000)
        self.band_mainstream_cap_spin.setValue(45_000)
        self.band_mainstream_cap_spin.setPrefix("밴드 제외 현재가 ≥ ")
        self.band_mainstream_cap_spin.setSuffix("원")
        self.band_mainstream_cap_spin.setMinimumWidth(190)
        third.addWidget(self.band_mainstream_cap_spin)

        self.band_price_min_spin = QSpinBox()
        self.band_price_min_spin.setRange(0, 1_000_000)
        self.band_price_min_spin.setSingleStep(1_000)
        self.band_price_min_spin.setValue(3_000)
        self.band_price_min_spin.setPrefix("밴드 최저 ")
        self.band_price_min_spin.setSuffix("원")
        third.addWidget(self.band_price_min_spin)

        self.band_price_max_spin = QSpinBox()
        self.band_price_max_spin.setRange(0, 1_000_000)
        self.band_price_max_spin.setSingleStep(1_000)
        self.band_price_max_spin.setValue(20_000)
        self.band_price_max_spin.setPrefix("밴드 최고 ")
        self.band_price_max_spin.setSuffix("원")
        third.addWidget(self.band_price_max_spin)

        self.cost_per_kg_spin = QSpinBox()
        self.cost_per_kg_spin.setRange(0, 100_000)
        self.cost_per_kg_spin.setSingleStep(500)
        self.cost_per_kg_spin.setValue(5_000)
        self.cost_per_kg_spin.setPrefix("의류 원가 ")
        self.cost_per_kg_spin.setSuffix("원/kg")
        third.addWidget(self.cost_per_kg_spin)

        third.addStretch(1)
        outer.addLayout(third)

        self.target_spin.valueChanged.connect(lambda _value: self._update_kpis())
        self.cutoff_edit.dateChanged.connect(lambda _value: self.reload())
        self.cutoff_guard.toggled.connect(lambda _value: self.reload())
        for spin in (
            self.auction_ratio_spin,
            self.band_mainstream_cap_spin,
            self.band_price_min_spin,
            self.band_price_max_spin,
            self.cost_per_kg_spin,
        ):
            spin.valueChanged.connect(lambda _value: self.reload())
        return card

    def _build_kpi_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(9)
        self.kpi_target, self.kpi_target_value = self._kpi_card("급매 대상")
        self.kpi_cash, self.kpi_cash_value = self._kpi_card("예상 확보 현금")
        self.kpi_profit, self.kpi_profit_value = self._kpi_card("예상 순수익")
        self.kpi_liquidity, self.kpi_liquidity_value = self._kpi_card("평균 유동성")
        for card in (self.kpi_target, self.kpi_cash, self.kpi_profit, self.kpi_liquidity):
            row.addWidget(card, 1)
        return row

    def _build_preset_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(self._field_label("프리셋"))
        self._preset_buttons: dict[str, QPushButton] = {}
        for key, label in _PRESETS:
            button = QPushButton(label)
            button.setCheckable(True)
            button.setProperty("variant", "subtle")
            button.setFixedHeight(32)
            button.clicked.connect(
                lambda _checked=False, preset=key: self._set_preset(preset)
            )
            self._preset_buttons[key] = button
            row.addWidget(button)
        self._preset_buttons["ALL_EXISTING"].setChecked(True)
        row.addStretch(1)
        self.refresh_button = QPushButton("🔄 새로고침")
        self.refresh_button.setFixedHeight(32)
        self.refresh_button.clicked.connect(self.reload)
        row.addWidget(self.refresh_button)
        return row

    def _build_guard_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(10)
        self.floor_guard = QCheckBox("최저 방어가 미만 차단")
        self.floor_guard.setChecked(True)
        row.addWidget(self.floor_guard)
        self.same_day_tag = QCheckBox("[당일발송] 태그")
        self.same_day_tag.setChecked(True)
        row.addWidget(self.same_day_tag)
        self.bundle_notice = QCheckBox("합배송 5,000원 문구")
        self.bundle_notice.setChecked(True)
        row.addWidget(self.bundle_notice)
        self.band_sync_first = QCheckBox(
            "☑ 밴드 판매 후보는 비교창에서 사용자 확인 후 처리"
        )
        self.band_sync_first.setChecked(True)
        self.band_sync_first.setEnabled(False)
        self.band_sync_first.setToolTip(
            "밴드 판매 확인과 번개 숨김은 이미지·연관어 비교창에서 직접 선택한 경우에만 실행됩니다."
        )
        row.addWidget(self.band_sync_first)
        row.addStretch(1)
        self.select_all_button = QPushButton("전체 선택")
        self.select_all_button.setFixedHeight(30)
        self.select_all_button.clicked.connect(lambda: self._set_all_checked(True))
        row.addWidget(self.select_all_button)
        self.select_none_button = QPushButton("전체 해제")
        self.select_none_button.setFixedHeight(30)
        self.select_none_button.clicked.connect(lambda: self._set_all_checked(False))
        row.addWidget(self.select_none_button)
        return row

    def _build_band_learning_row(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        row = QHBoxLayout(card)
        row.setContentsMargins(9, 6, 9, 6)
        row.setSpacing(8)
        self.band_match_button = QPushButton(
            "🔴 1순위: 2계정 30일 밴드 판매 감지 (이미지·연관어 매칭)"
        )
        self.band_reconcile_button = self.band_match_button
        self.band_match_button.setFixedHeight(36)
        self.band_match_button.setStyleSheet(
            f"background-color: {ERROR}; color: #FFF7F7; font-weight: 800; padding: 0 10px;"
        )
        self.band_match_button.clicked.connect(self._run_band_match_scan)
        row.addWidget(self.band_match_button)
        self.band_learning_button = QPushButton(
            "🧠 밴드 2개월 전체 학습 (판매+미판매 시세 수집)"
        )
        self.band_learning_button.setFixedHeight(36)
        self.band_learning_button.clicked.connect(self._run_band_learning)
        row.addWidget(self.band_learning_button)
        self.band_daily_button = QPushButton(
            "🌙 밴드 판매완료 동기화(내 2계정→번개숨김) + 7일 학습"
        )
        self.band_daily_button.setFixedHeight(36)
        self.band_daily_button.setToolTip(
            "default·slot2 내 게시글만 읽고, OS 판매완료 후 번개장터는 숨김 처리합니다."
        )
        self.band_daily_button.clicked.connect(
            lambda: self.run_band_daily_sync_and_learn(manual=True)
        )
        row.addWidget(self.band_daily_button)
        self.band_daily_badge = QLabel("최근 완료: 기록 없음")
        self.band_daily_badge.setStyleSheet(f"color: {MUTED}; font-size: 10px;")
        row.addWidget(self.band_daily_badge)
        row.addStretch(1)
        self._refresh_band_daily_badge()
        return card

    def _refresh_band_daily_badge(self) -> None:
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT last_succeeded_at FROM scheduler_checkpoints WHERE task_key = ?;",
                ("band_daily_sync_2130",),
            ).fetchone()
        value = str(row["last_succeeded_at"] or "") if row else ""
        badge = f"최근 완료: {value[:16].replace('T', ' ')}" if value else "최근 완료: 기록 없음"
        self.band_daily_badge.setText(badge)

    def _build_table(self) -> QTableWidget:
        self.table = QTableWidget(0, 16)
        self.table.setHorizontalHeaderLabels(
            (
                "선택",
                "SKU",
                "상품",
                "브랜드",
                "사이즈",
                "등급",
                "사입가",
                "추정무게·유효원가",
                "현재가",
                "번개 급매가",
                "밴드 급매가",
                "번개 최저 방어선",
                "예상 수익",
                "유동성",
                "채널",
                "AI 급매 근거",
            )
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.SelectedClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        self.table.setWordWrap(False)
        self.table.setShowGrid(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(_COL_TITLE, QHeaderView.ResizeMode.Stretch)
        header.setStretchLastSection(False)
        for column, width in {
            _COL_CHECK: 34,
            _COL_SKU: 95,
            _COL_BRAND: 95,
            _COL_SIZE: 60,
            _COL_TIER: 64,
            _COL_COST: 76,
            _COL_WEIGHT_COST: 96,
            _COL_CURRENT: 80,
            _COL_BUNJANG: 82,
            _COL_BAND: 82,
            _COL_FLOOR: 76,
            _COL_LIQUIDITY: 52,
            _COL_CHANNELS: 78,
            _COL_PROFIT: 86,
            _COL_RATIONALE: 180,
        }.items():
            self.table.setColumnWidth(column, width)
        self.table.cellChanged.connect(self._on_cell_changed)
        return self.table

    def _build_action_bar(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        bar = QHBoxLayout(card)
        bar.setContentsMargins(10, 8, 10, 8)
        bar.setSpacing(8)

        self.action_label = QLabel("대기")
        self.action_label.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
        bar.addWidget(self.action_label)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        self.progress.setMinimumWidth(150)
        self.progress.setVisible(False)
        bar.addWidget(self.progress)
        bar.addStretch(1)

        self.bunjang_button = QPushButton("⚡ 번개 급매만")
        self.bunjang_button.setFixedHeight(38)
        self.bunjang_button.clicked.connect(self._run_bunjang_only)
        bar.addWidget(self.bunjang_button)

        self.band_button = QPushButton("🟢 밴드 예약만")
        self.band_button.setFixedHeight(38)
        self.band_button.clicked.connect(self._run_band_only)
        bar.addWidget(self.band_button)

        self.copy_button = QPushButton("📋 밴드 문구 복사")
        self.copy_button.setFixedHeight(38)
        self.copy_button.clicked.connect(self._copy_band_copy)
        bar.addWidget(self.copy_button)

        self.restore_button = QPushButton("↩ 번개 백업 복원")
        self.restore_button.setFixedHeight(38)
        self.restore_button.setProperty("variant", "subtle")
        self.restore_button.clicked.connect(self._run_restore)
        bar.addWidget(self.restore_button)

        self.full_button = QPushButton("🔥 원클릭 급매 채널링")
        self.full_button.setFixedHeight(42)
        self.full_button.setStyleSheet(
            f"background-color: {SUCCESS}; border: 1px solid {SUCCESS}; "
            "color: #06251A; font-weight: 800; border-radius: 8px; padding: 0 18px;"
        )
        self.full_button.clicked.connect(self._run_full_channeling)
        bar.addWidget(self.full_button)
        return card

    @staticmethod
    def _field_label(text: str) -> QLabel:
        label = QLabel(text)
        label.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
        return label

    def _kpi_card(self, title: str) -> tuple[QFrame, QLabel]:
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(2)
        caption = QLabel(title)
        caption.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
        value = QLabel("-")
        value.setStyleSheet(f"color: {SUCCESS}; font-size: 20px; font-weight: 800;")
        layout.addWidget(caption)
        layout.addWidget(value)
        return card, value

    # --------------------------------------------------------------- policy
    def current_policy(self) -> CashflowPolicy:
        cutoff = self.cutoff_edit.date().toString("yyyy-MM-dd")
        start = self.band_time_edit.time()
        return CashflowPolicy(
            target_cash_krw=int(self.target_spin.value()),
            band_auction_ratio=self.auction_ratio_spin.value() / 100.0,
            cutoff_date_kst=cutoff,
            exclude_new_sourcing=self.cutoff_guard.isChecked(),
            band_daily_limit=int(self.band_limit_spin.value()),
            band_start_hour_kst=int(start.hour()),
            band_start_minute_kst=(int(start.minute()) // 10) * 10,
            allow_below_floor=not self.floor_guard.isChecked(),
            band_max_bunjang_price_for_mainstream_krw=int(
                self.band_mainstream_cap_spin.value()
            ),
            band_min_price_krw=int(self.band_price_min_spin.value()),
            band_max_price_krw=int(self.band_price_max_spin.value()),
            cost_per_kg_krw=int(self.cost_per_kg_spin.value()),
        )

    def _snap_band_time(self, value: QTime) -> None:
        snapped = QTime(value.hour(), (value.minute() // 10) * 10)
        if snapped != value:
            self.band_time_edit.blockSignals(True)
            self.band_time_edit.setTime(snapped)
            self.band_time_edit.blockSignals(False)

    def _set_preset(self, preset: str) -> None:
        self._preset = preset
        for key, button in self._preset_buttons.items():
            button.setChecked(key == preset)
        self.reload()

    # -------------------------------------------------------------- loading
    def reload(self, *, sync: bool = False) -> None:
        if self.has_running_task():
            return
        request = (self._preset, self.current_policy())
        if sync:
            self._load_generation += 1
            self._pending_load = None
            if self._load_worker is not None and self._load_worker.isRunning():
                self._load_worker.wait()
            self._load_worker = None
            self._load_candidates(*request)
            return
        if self._load_worker is not None and self._load_worker.isRunning():
            self._pending_load = request
            return
        self._start_candidate_load(*request)

    def _reload_after_task(self) -> None:
        self.reload()

    def _fetch_candidates(
        self, preset: str, policy: CashflowPolicy
    ) -> Sequence[CashflowCandidate]:
        lister = getattr(self._runtime, "list_cashflow_candidates", None)
        if callable(lister):
            return lister(preset, policy)
        return self._service.list_candidates(preset, policy)

    def _start_candidate_load(self, preset: str, policy: CashflowPolicy) -> None:
        self._load_generation += 1
        generation = self._load_generation
        worker = _CashflowLoadWorker(
            generation,
            lambda: self._fetch_candidates(preset, policy),
            self,
        )
        worker.completed.connect(self._on_candidates_loaded)
        worker.finished.connect(worker.deleteLater)
        self._load_worker = worker
        worker.start()

    def _on_candidates_loaded(
        self, generation: int, succeeded: bool, result: object
    ) -> None:
        if generation != self._load_generation:
            return
        self._load_worker = None
        pending = self._pending_load
        self._pending_load = None
        if pending is not None:
            self._start_candidate_load(*pending)
            return
        if succeeded:
            candidates = result
        else:
            self.status_message.emit(f"급매 후보 조회 실패: {result}")
            candidates = []
        self._set_candidates(candidates)

    def _load_candidates(
        self,
        preset: str | None = None,
        policy: CashflowPolicy | None = None,
    ) -> None:
        selected_preset = preset or self._preset
        selected_policy = policy or self.current_policy()
        try:
            candidates = self._fetch_candidates(selected_preset, selected_policy)
        except Exception as exc:
            self.status_message.emit(f"급매 후보 조회 실패: {exc}")
            candidates = []
        self._set_candidates(candidates)

    def _set_candidates(self, candidates: object) -> None:
        if not isinstance(candidates, Sequence):
            candidates = []
        self._candidates = candidates
        self._candidate_by_id = {item.sku_id: item for item in candidates}
        self._price_overrides = {
            sku_id: value
            for sku_id, value in self._price_overrides.items()
            if sku_id in self._candidate_by_id
        }
        self._selected_ids = {
            item.sku_id for item in candidates
        }
        self._render_table()
        self._update_kpis()

    def _render_table(self) -> None:
        policy = self.current_policy()
        self._updating_table = True
        updates_enabled = self.table.updatesEnabled()
        signals_blocked = self.table.signalsBlocked()
        sorting_enabled = self.table.isSortingEnabled()
        try:
            self.table.setUpdatesEnabled(False)
            self.table.blockSignals(True)
            self.table.setSortingEnabled(False)
            self.table.setRowCount(0)
            self.table.setRowCount(len(self._candidates))
            for row, candidate in enumerate(self._candidates):
                self._render_row(row, candidate, policy=policy)
        finally:
            self.table.setSortingEnabled(sorting_enabled)
            self.table.blockSignals(signals_blocked)
            self.table.setUpdatesEnabled(updates_enabled)
            self._updating_table = False

    def _render_row(
        self, row: int, candidate: CashflowCandidate, *, policy: CashflowPolicy
    ) -> None:
        check = QTableWidgetItem()
        check.setFlags(
            Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable
        )
        check.setCheckState(
            Qt.CheckState.Checked
            if candidate.sku_id in self._selected_ids
            else Qt.CheckState.Unchecked
        )
        self.table.setItem(row, _COL_CHECK, check)

        bunjang, band = self._price_overrides.get(
            candidate.sku_id,
            (
                candidate.recommended_bunjang_price_krw,
                candidate.recommended_band_price_krw,
            ),
        )
        values: tuple[tuple[int, str], ...] = (
            (_COL_SKU, candidate.sku_id),
            (_COL_TITLE, candidate.title),
            (_COL_BRAND, candidate.brand),
            (_COL_SIZE, candidate.size),
            (_COL_TIER, candidate.market_tier),
            (_COL_COST, _fmt_krw(candidate.sourcing_cost_krw)),
            (
                _COL_WEIGHT_COST,
                (
                    f"{candidate.estimated_weight_kg:g}kg · "
                    f"{_fmt_krw(candidate.effective_cost_krw)}원"
                ),
            ),
            (_COL_CURRENT, _fmt_krw(candidate.current_price_krw)),
            (_COL_BUNJANG, _fmt_krw(bunjang) if candidate.bunjang_eligible and bunjang else "-"),
            (_COL_BAND, _fmt_krw(band) if candidate.band_eligible and band else "-"),
            (_COL_FLOOR, _fmt_krw(candidate.bunjang_floor_krw)),
            (_COL_LIQUIDITY, str(candidate.liquidity_score)),
            (_COL_CHANNELS, self._channel_label(candidate)),
            (_COL_RATIONALE, candidate.ai_price_rationale),
        )
        for column, text in values:
            item = QTableWidgetItem(text)
            if column not in {
                _COL_COST,
                _COL_BUNJANG,
                _COL_BAND,
            }:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if column in {_COL_COST, _COL_BUNJANG, _COL_BAND}:
                item.setTextAlignment(
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                )
            eligible_price = (
                candidate.bunjang_eligible
                if column == _COL_BUNJANG
                else candidate.band_eligible
                if column == _COL_BAND
                else True
            )
            if column in {_COL_BUNJANG, _COL_BAND} and not eligible_price:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                item.setForeground(Qt.GlobalColor.gray)
            if column == _COL_WEIGHT_COST:
                item.setToolTip(
                    "실사입가가 없으면 추정무게 × "
                    f"{policy.cost_per_kg_krw:,}원/kg으로 자동 산출합니다."
                )
            if column == _COL_FLOOR:
                item.setToolTip(
                    "번개페이 수수료 6% + 최소마진 + kg 원가를 전액 방어하는 하한입니다."
                )
            if column in {_COL_BUNJANG, _COL_BAND, _COL_RATIONALE}:
                item.setToolTip(candidate.ai_price_rationale)
            self.table.setItem(row, column, item)

        profit_item = QTableWidgetItem(self._profit_text(candidate, bunjang, band))
        profit_item.setFlags(
            profit_item.flags() & ~Qt.ItemFlag.ItemIsEditable
        )
        self.table.setItem(row, _COL_PROFIT, profit_item)
        self._paint_price_guards(row, candidate, bunjang, band)
        self.table.setRowHeight(row, 32)

    @staticmethod
    def _profit_text(
        candidate: CashflowCandidate,
        bunjang: int | None,
        band: int | None,
    ) -> str:
        choices: list[tuple[int, int]] = []
        if candidate.bunjang_eligible and bunjang is not None:
            net = int(round(bunjang * (1 - 0.06)))
            choices.append((net, net - candidate.effective_cost_krw))
        if candidate.band_eligible and band is not None:
            choices.append((band, band - candidate.effective_cost_krw))
        if not choices:
            return "-"
        if not candidate.cost_known and candidate.effective_cost_krw <= 0:
            return "사입가 미입력"
        return _fmt_krw(max(choices, key=lambda item: item[0])[1])

    @staticmethod
    def _channel_label(candidate: CashflowCandidate) -> str:
        if candidate.bunjang_eligible and candidate.band_eligible:
            return "번개 + 밴드"
        if candidate.bunjang_eligible:
            return "번개만"
        if candidate.band_eligible:
            return "밴드만"
        return "-"

    def _paint_price_guards(
        self,
        row: int,
        candidate: CashflowCandidate,
        bunjang: int | None,
        band: int | None,
    ) -> None:
        for column, price, floor in (
            (_COL_BUNJANG, bunjang, candidate.bunjang_floor_krw),
            (_COL_BAND, band, candidate.band_floor_krw),
        ):
            item = self.table.item(row, column)
            if item is None:
                continue
            eligible = (
                candidate.bunjang_eligible
                if column == _COL_BUNJANG
                else candidate.band_eligible
            )
            if not eligible:
                item.setForeground(Qt.GlobalColor.gray)
                continue
            if price is not None and price < floor:
                item.setForeground(Qt.GlobalColor.red)
                item.setToolTip(
                    f"최저 방어가 {floor:,}원 미만입니다. 손실 가드를 해제해야 반영됩니다."
                )
            else:
                item.setForeground(Qt.GlobalColor.white)
                item.setToolTip(f"최저 방어가 {floor:,}원")

    def _update_kpis(self) -> None:
        candidates = self._candidates
        outcomes = [
            self._best_channel_outcome(item)
            for item in candidates
        ]
        cash = sum(outcome[0] for outcome in outcomes if outcome is not None)
        profits = [outcome[1] for outcome in outcomes if outcome is not None]
        liquidity = (
            sum(item.liquidity_score for item in candidates) / len(candidates)
            if candidates
            else 0.0
        )
        self.kpi_target_value.setText(f"{len(candidates):,}건")
        self.kpi_cash_value.setText(f"₩{cash:,}")
        self.kpi_profit_value.setText(
            f"₩{sum(profits):,}" if profits else "-"
        )
        self.kpi_profit_value.setStyleSheet(
            f"color: {SUCCESS if sum(profits) >= 0 else ERROR}; "
            "font-size: 20px; font-weight: 800;"
        )
        self.kpi_liquidity_value.setText(f"{liquidity:.1f}")
        target = int(self.target_spin.value())
        reached = cash >= target > 0
        self.kpi_cash_value.setStyleSheet(
            f"color: {SUCCESS if reached else GOLD}; "
            "font-size: 20px; font-weight: 800;"
        )

    def _effective_prices(
        self, candidate: CashflowCandidate
    ) -> tuple[int | None, int | None]:
        bunjang, band = self._price_overrides.get(
            candidate.sku_id,
            (
                candidate.recommended_bunjang_price_krw,
                candidate.recommended_band_price_krw,
            ),
        )
        return bunjang, band

    def _best_channel_outcome(
        self, candidate: CashflowCandidate
    ) -> tuple[int, int] | None:
        bunjang, band = self._effective_prices(candidate)
        outcomes: list[tuple[int, int]] = []
        if candidate.bunjang_eligible and bunjang is not None:
            proceeds = int(round(bunjang * (1 - 0.06)))
            outcomes.append((proceeds, proceeds - candidate.effective_cost_krw))
        if candidate.band_eligible and band is not None:
            outcomes.append((band, band - candidate.effective_cost_krw))
        return max(outcomes, key=lambda item: item[0]) if outcomes else None

    # ------------------------------------------------------------- selection
    def _set_all_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._updating_table = True
        try:
            for row in range(self.table.rowCount()):
                item = self.table.item(row, _COL_CHECK)
                if item is not None:
                    item.setCheckState(state)
        finally:
            self._updating_table = False
        self._sync_selection()

    def _sync_selection(self) -> None:
        selected: set[str] = set()
        for row in range(self.table.rowCount()):
            check = self.table.item(row, _COL_CHECK)
            sku_id_item = self.table.item(row, _COL_SKU)
            if (
                check is not None
                and sku_id_item is not None
                and check.checkState() == Qt.CheckState.Checked
            ):
                selected.add(sku_id_item.text())
        self._selected_ids = selected
        self._update_kpis()

    def _on_cell_changed(self, row: int, column: int) -> None:
        if self._updating_table:
            return
        sku_item = self.table.item(row, _COL_SKU)
        if sku_item is None:
            return
        sku_id = sku_item.text()
        candidate = self._candidate_by_id.get(sku_id)
        if column == _COL_CHECK:
            self._sync_selection()
            return
        if candidate is None:
            return
        if column == _COL_COST:
            self._edit_cost(row, candidate)
            return
        if column in {_COL_BUNJANG, _COL_BAND}:
            if (
                column == _COL_BUNJANG and not candidate.bunjang_eligible
            ) or (column == _COL_BAND and not candidate.band_eligible):
                self._render_table()
                return
            self._edit_price(row, candidate, column)

    def _edit_cost(self, row: int, candidate: CashflowCandidate) -> None:
        item = self.table.item(row, _COL_COST)
        value = _parse_krw(item.text()) if item is not None else None
        if value is None or value < 0:
            self.status_message.emit("사입가는 0원 이상의 정수 KRW여야 합니다.")
            self._render_table()
            return
        if value == candidate.sourcing_cost_krw:
            return
        updater = getattr(
            self._runtime, "update_cashflow_sourcing_cost", None
        )
        try:
            if callable(updater):
                updater(candidate.sku_id, value)
            else:
                self._service.update_sourcing_cost(candidate.sku_id, value)
        except Exception as exc:
            self.status_message.emit(f"사입가 저장 실패: {exc}")
            self._render_table()
            return
        self._price_overrides.pop(candidate.sku_id, None)
        self.reload()
        self.status_message.emit(f"사입가 저장 완료 · {candidate.sku_id} · {value:,}원")

    def _edit_price(
        self, row: int, candidate: CashflowCandidate, column: int
    ) -> None:
        item = self.table.item(row, column)
        value = _parse_krw(item.text()) if item is not None else None
        if value is None or value <= 0:
            self.status_message.emit("급매가는 양의 정수 KRW여야 합니다.")
            self._render_table()
            return
        floor = (
            candidate.bunjang_floor_krw
            if column == _COL_BUNJANG
            else candidate.band_floor_krw
        )
        if self.floor_guard.isChecked() and value < floor:
            self.status_message.emit(
                f"손해 방지 가드: {floor:,}원 미만 급매가는 적용할 수 없습니다."
            )
            self._render_table()
            return
        current_bunjang, current_band = self._price_overrides.get(
            candidate.sku_id,
            (
                candidate.recommended_bunjang_price_krw,
                candidate.recommended_band_price_krw,
            ),
        )
        bunjang = value if column == _COL_BUNJANG else current_bunjang
        band = value if column == _COL_BAND else current_band
        self._price_overrides[candidate.sku_id] = (bunjang, band)
        self._updating_table = True
        try:
            self.table.item(row, _COL_BUNJANG).setText(_fmt_krw(bunjang or 0))
            self.table.item(row, _COL_BAND).setText(_fmt_krw(band or 0))
            profit = self.table.item(row, _COL_PROFIT)
            if profit is not None:
                profit.setText(self._profit_text(candidate, bunjang, band))
            self._paint_price_guards(row, candidate, bunjang, band)
        finally:
            self._updating_table = False
        self._update_kpis()

    def selected_candidates(self) -> list[CashflowCandidate]:
        result: list[CashflowCandidate] = []
        for candidate in self._candidates:
            if candidate.sku_id not in self._selected_ids:
                continue
            bunjang, band = self._price_overrides.get(
                candidate.sku_id,
                (
                    candidate.recommended_bunjang_price_krw,
                    candidate.recommended_band_price_krw,
                ),
            )
            result.append(
                replace(
                    candidate,
                    recommended_bunjang_price_krw=bunjang,
                    recommended_band_price_krw=band,
                )
            )
        return result

    # ---------------------------------------------------------------- actions
    def has_running_task(self) -> bool:
        return self._task is not None and self._task.isRunning()

    def _band_mode(self) -> str:
        value = self.band_mode_combo.currentData()
        return str(value or "SHELL")

    def _require_runtime(self) -> object | None:
        if self._runtime is None:
            self.status_message.emit("런타임 서비스가 연결되지 않았습니다.")
            return None
        return self._runtime

    def _confirm(self, title: str, summary: str) -> bool:
        answer = QMessageBox.question(
            self,
            title,
            summary,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _selection_summary(self, items: Sequence[CashflowCandidate]) -> str:
        policy = self.current_policy()
        bunjang_total = sum(
            int(item.recommended_bunjang_price_krw or 0)
            for item in items
            if item.bunjang_eligible
        )
        band_total = sum(
            int(item.recommended_band_price_krw or 0)
            for item in items
            if item.band_eligible
        )
        scheduled = self.band_time_edit.time().toString("HH:mm")
        rounds = (len(items) + max(1, policy.band_daily_limit) - 1) // max(
            1, policy.band_daily_limit
        )
        return (
            f"선택 {len(items):,}건을 급매 처리합니다.\n"
            f"번개 예상 합계 ₩{bunjang_total:,} · 밴드 예상 합계 ₩{band_total:,}\n"
            f"밴드 예약: 회차당 최대 {policy.band_daily_limit}건 "
            f"(default 30 → slot2 30), KST {scheduled} 시작, {rounds}일 배분\n"
            f"손실 가드: {'사용' if not policy.allow_below_floor else '해제'}\n\n"
            "계속할까요?"
        )

    def _run_bunjang_only(self) -> None:
        runtime = self._require_runtime()
        if runtime is None:
            return
        items = [
            item for item in self.selected_candidates() if item.bunjang_eligible
        ]
        if not items:
            self.status_message.emit("급매 처리할 상품을 선택해 주세요.")
            return
        if not self._confirm("번개 급매 반영", self._selection_summary(items)):
            return
        policy = self.current_policy()
        command = getattr(runtime, "apply_and_push_bunjang_urgent", None)
        if not callable(command):
            self.status_message.emit("번개 급매 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "번개 급매 반영 중...",
            lambda report: command(
                items,
                add_same_day_tag=self.same_day_tag.isChecked(),
                add_bundle_notice=self.bundle_notice.isChecked(),
                allow_below_floor=policy.allow_below_floor,
                policy=policy,
                progress_callback=report,
            ),
            self._finish_bunjang,
            progress_label="번개 급매 반영 중...",
        )

    def _run_band_only(self) -> None:
        runtime = self._require_runtime()
        if runtime is None:
            return
        items = [item for item in self.selected_candidates() if item.band_eligible]
        if not items:
            self.status_message.emit("밴드 예약할 상품을 선택해 주세요.")
            return
        if not self._confirm("밴드 예약 등록", self._selection_summary(items)):
            return
        policy = self.current_policy()
        command = getattr(runtime, "enqueue_band_channeling_reservations", None)
        if not callable(command):
            self.status_message.emit("밴드 예약 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "밴드 예약 등록 중...",
            lambda report: command(
                items,
                mode=self._band_mode(),
                allow_below_floor=policy.allow_below_floor,
                policy=policy,
            ),
            self._finish_band,
            progress_label="밴드 예약 등록 중...",
        )

    def _run_restore(self) -> None:
        runtime = self._require_runtime()
        if runtime is None:
            return
        items = self.selected_candidates()
        if not items:
            self.status_message.emit("복원할 상품을 선택해 주세요.")
            return
        summary = (
            f"선택 {len(items):,}건의 번개 가격·제목·설명을 급매 이전 백업으로 "
            "복원합니다.\n[당일발송] 태그와 급매 문구는 제거됩니다.\n\n계속할까요?"
        )
        if not self._confirm("번개 백업 복원", summary):
            return
        command = getattr(runtime, "restore_and_push_bunjang_backup", None)
        if not callable(command):
            self.status_message.emit("백업 복원 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "번개 백업 복원 중...",
            lambda report: command(
                [item.sku_id for item in items],
                progress_callback=report,
            ),
            self._finish_restore,
            progress_label="번개 백업 복원 중...",
        )

    def _run_band_reconcile(self) -> None:
        # Compatibility slot for older callers; always routes through human review.
        self._run_band_match_scan()

    def _run_band_match_scan(self) -> None:
        runtime = self._require_runtime()
        command = getattr(runtime, "find_band_sold_match_candidates", None)
        if not callable(command):
            self.status_message.emit("밴드 이미지·연관어 매칭 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "밴드 2계정 판매 후보 확인 중...",
            lambda report: command(progress_callback=report),
            self._finish_band_match_scan,
            progress_label="2계정 30일 밴드 판매 감지 · 후보는 확인 후 처리",
        )

    def _run_band_learning(self) -> None:
        runtime = self._require_runtime()
        command = getattr(runtime, "learn_band_market_history", None)
        if not callable(command):
            self.status_message.emit("밴드 시세 학습 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "밴드 60일 판매·미판매 학습 중...",
            lambda report: command(progress_callback=report),
            self._finish_band_learning,
            progress_label="밴드 2개월 전체 학습 · 읽기 전용 수집",
        )

    def run_band_daily_sync_and_learn(self, *, manual: bool) -> None:
        runtime = self._require_runtime()
        command = getattr(runtime, "run_band_daily_sync_and_learn", None)
        if not callable(command):
            self.status_message.emit("밴드 일일 동기화 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "밴드 판매완료 동기화·7일 학습 중...",
            lambda report: command(manual=manual, progress_callback=report),
            self._finish_band_daily_sync,
            progress_label="내 2계정 판매완료 → 번개 숨김 → 최근 7일 학습",
        )

    def _finish_band_daily_sync(self, result: object) -> None:
        self._reload_after_task()
        self._refresh_band_daily_badge()
        if isinstance(result, dict) and result.get("skipped"):
            self.status_label.setText("밴드 회차 완료")
            self.status_message.emit(str(result.get("reason") or "해당 회차를 건너뛰었습니다."))
            return
        sync = result.get("sync", {}) if isinstance(result, dict) else {}
        posts = result.get("posts", []) if isinstance(result, dict) else []
        detected = int(sync.get("band_sold_detected", 0)) if isinstance(sync, dict) else 0
        marked = len(sync.get("os_marked_sold", ())) if isinstance(sync, dict) else 0
        hidden = len(sync.get("bunjang_hidden", ())) if isinstance(sync, dict) else 0
        pending = len(sync.get("pending_review", ())) if isinstance(sync, dict) else 0
        hide_failed = len(sync.get("bunjang_hide_failed", ())) if isinstance(sync, dict) else 0
        sold = sum(bool(getattr(post, "is_sold", False)) for post in posts)
        self.status_label.setText("밴드 일일 동기화 완료")
        self.status_message.emit(
            f"밴드 판매 감지 {detected}건 · OS SOLD {marked}건 · 번개 숨김 {hidden}건 · "
            f"7일 학습 {len(posts)}건(판매 {sold}/미판매 {len(posts) - sold})"
            + (f" · 수동 확인 {pending}건" if pending else "")
            + (f" · 숨김 실패 {hide_failed}건" if hide_failed else "")
        )

    def _finish_band_match_scan(self, result: object) -> None:
        candidates = list(result) if isinstance(result, (list, tuple)) else []
        if not candidates:
            self.status_label.setText("밴드 매칭 완료")
            self.status_message.emit("30일 밴드 게시글에서 매칭 후보를 찾지 못했습니다.")
            return
        self._pending_band_match_candidates = candidates

    def _show_band_match_dialog(self, candidates: Sequence[object]) -> None:
        from nnos.hud.widgets.band_sold_match_dialog import BandSoldMatchDialog

        dialog = BandSoldMatchDialog(
            candidates,
            parent=self,
            confirm_callback=self._confirm_band_sold_candidates,
        )
        dialog.exec()

    def _confirm_band_sold_candidates(self, candidates: Sequence[object]) -> None:
        runtime = self._require_runtime()
        command = getattr(runtime, "confirm_band_sold_match_candidates", None)
        if not callable(command):
            self.status_message.emit("확인된 판매 반영 서비스가 연결되지 않았습니다.")
            return
        selected = tuple(candidates)
        self._start_task(
            "사용자 확인 밴드 판매 반영 중...",
            lambda report: command(selected, progress_callback=report),
            self._finish_band_reconcile,
            progress_label="확인된 행만 OS 판매완료 → 연결 번개 숨김",
        )

    def _finish_band_learning(self, result: object) -> None:
        self._reload_after_task()
        posts = list(result) if isinstance(result, (list, tuple)) else []
        sold = sum(bool(getattr(post, "is_sold", False)) for post in posts)
        self.status_label.setText("밴드 학습 완료")
        self.status_message.emit(
            f"밴드 60일 학습 완료 · 수집 {len(posts):,}건 · "
            f"판매 {sold:,}건 · 미판매 {len(posts) - sold:,}건"
        )

    def _run_full_channeling(self) -> None:
        runtime = self._require_runtime()
        if runtime is None:
            return
        items = self.selected_candidates()
        if not items:
            self.status_message.emit("급매 처리할 상품을 선택해 주세요.")
            return
        if not self._confirm("원클릭 급매 채널링", self._selection_summary(items)):
            return
        policy = self.current_policy()
        command = getattr(runtime, "execute_full_cashflow_channeling", None)
        if not callable(command):
            self.status_message.emit("급매 채널링 서비스가 연결되지 않았습니다.")
            return
        def operation(report: ProgressReport) -> object:
            return command(
                items,
                add_same_day_tag=self.same_day_tag.isChecked(),
                add_bundle_notice=self.bundle_notice.isChecked(),
                band_mode=self._band_mode(),
                allow_below_floor=policy.allow_below_floor,
                policy=policy,
                progress_callback=report,
            )

        self._start_task(
            "원클릭 급매 채널링 중...",
            operation,
            self._finish_full,
            progress_label="원클릭 급매 채널링 중...",
        )

    def _copy_band_copy(self) -> None:
        items = [item for item in self.selected_candidates() if item.band_eligible]
        if not items:
            self.status_message.emit("문구를 만들 상품을 선택해 주세요.")
            return
        mode = "URGENT_SALE" if self._band_mode() == "SHELL" else self._band_mode()
        builder = getattr(self._runtime, "build_band_urgent_copy", None)
        try:
            if callable(builder):
                text = builder(items, mode=mode)
            else:
                text = self._service.build_band_copy_text(items, mode=mode)
            QApplication.clipboard().setText(text)
        except Exception as exc:
            self.status_message.emit(f"밴드 문구 생성 실패: {exc}")
            return
        self.status_message.emit(
            f"밴드 문구 {len(items):,}건을 클립보드에 복사했습니다."
        )

    # ------------------------------------------------------------- task glue
    def _start_task(
        self,
        label: str,
        operation: ProgressOperation,
        handler: ResultHandler,
        *,
        progress_label: str,
    ) -> None:
        if self.has_running_task():
            self.status_message.emit("이미 급매 작업이 진행 중입니다.")
            return
        self.status_label.setText(label)
        self.action_label.setText(progress_label)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self._set_actions_enabled(False)
        task = _CashflowTask(operation, self)
        task.progress.connect(self._on_task_progress)
        task.completed.connect(self._on_task_completed)
        task.finished.connect(self._on_task_closed)
        self._task = task
        self._task_handler = handler
        task.start()

    def _set_actions_enabled(self, enabled: bool) -> None:
        for widget in (
            self.band_match_button,
            self.band_learning_button,
            self.band_daily_button,
            self.full_button,
            self.bunjang_button,
            self.band_button,
            self.restore_button,
            self.copy_button,
            self.refresh_button,
        ):
            widget.setEnabled(enabled)

    def _on_task_progress(self, current: int, total: int, label: str) -> None:
        if total > 0:
            self.progress.setRange(0, total)
            self.progress.setValue(current)
        self.action_label.setText(label or "진행 중...")
        self.task_progress.emit(current, total, label)

    def _on_task_completed(self, succeeded: bool, result: object) -> None:
        if succeeded:
            handler = self._task_handler
            self._task_handler = None
            if handler is not None:
                handler(result)
        else:
            self.status_label.setText("실패")
            self.status_message.emit(f"급매 작업 실패: {result}")
        self.task_finished.emit()

    def _on_task_closed(self) -> None:
        self._task = None
        self._task_handler = None
        self.progress.setVisible(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.action_label.setText("대기")
        self._set_actions_enabled(True)
        if self.status_label.text().startswith("번개") or self.status_label.text().startswith(
            "밴드"
        ):
            self.status_label.setText("완료")
        pending_candidates = self._pending_band_match_candidates
        self._pending_band_match_candidates = None
        if pending_candidates:
            self._show_band_match_dialog(pending_candidates)

    @staticmethod
    def _changed_ids(result: object) -> list[str]:
        if not isinstance(result, dict):
            return []
        raw = result.get("skus_changed")
        if raw is None:
            raw = result.get("applied_sku_ids")
        if raw is None:
            raw = result.get("local_applied_sku_ids", ())
        if isinstance(raw, (list, tuple)):
            return [str(item) for item in raw if str(item)]
        return []

    def _finish_bunjang(self, result: object) -> None:
        self._reload_after_task()
        changed = self._changed_ids(result)
        if changed:
            self.skus_changed.emit(changed)
        if isinstance(result, dict):
            self.status_label.setText("번개 완료")
            self.status_message.emit(
                "번개 급매 반영 완료 · "
                f"적용 {result.get('applied_count', 0)}건 · "
                f"차단 {result.get('blocked_count', 0)}건 · "
                f"실패 {result.get('failed_count', 0)}건"
            )

    def _finish_band(self, result: object) -> None:
        self._reload_after_task()
        if isinstance(result, dict):
            queued = result.get("queued", ())
            changed = [
                str(item.get("sku_id", ""))
                for item in queued
                if isinstance(item, dict) and item.get("sku_id")
            ]
            if changed:
                self.skus_changed.emit(changed)
            accounts: dict[str, int] = {}
            for item in queued:
                if isinstance(item, dict):
                    account = str(item.get("account_id") or "default")
                    accounts[account] = accounts.get(account, 0) + 1
            account_text = " · ".join(
                f"{account} {count}건" for account, count in accounts.items()
            )
            self.status_label.setText("밴드 완료")
            self.status_message.emit(
                "밴드 예약 완료 · "
                f"등록 {result.get('queued_count', 0)}건 · "
                f"{account_text or '계정 미배정'} · "
                f"이미 채널링 {len(result.get('already_channeled', ()))}건 · "
                f"차단 {result.get('blocked_count', 0)}건 · "
                f"실패 {result.get('failed_count', 0)}건 · "
                f"{result.get('days_span', 0)}일 배분"
            )

    def _finish_restore(self, result: object) -> None:
        self._reload_after_task()
        if isinstance(result, dict):
            changed = [str(item) for item in result.get("restored_sku_ids", ())]
            if changed:
                self.skus_changed.emit(changed)
            self.status_label.setText("복원 완료")
            self.status_message.emit(
                "번개 백업 복원 완료 · "
                f"복원 {result.get('restored_count', 0)}건 · "
                f"건너뜀 {result.get('skipped_count', 0)}건 · "
                f"실패 {result.get('failed_count', 0)}건"
            )

    def _finish_band_reconcile(self, result: object) -> None:
        self._reload_after_task()
        if isinstance(result, dict):
            changed = [
                *[str(item) for item in result.get("os_marked_sold", ())],
                *[str(item) for item in result.get("bunjang_hidden", ())],
            ]
            if changed:
                self.skus_changed.emit(list(dict.fromkeys(changed)))
            self.status_label.setText("1순위 완료")
            self.status_message.emit(
                "1순위 완료 · 밴드 판매 감지 "
                f"{result.get('band_sold_detected', 0)}건 · "
                f"OS 완료 {len(result.get('os_marked_sold', ()))}건 · "
                f"번개 숨김 {len(result.get('bunjang_hidden', ()))}건 · "
                f"숨김 실패 {len(result.get('bunjang_hide_failed', ()))}건 · "
                f"미매칭 {len(result.get('unmatched_signals', ()))}건"
            )

    def _finish_full(self, result: object) -> None:
        self._reload_after_task()
        if isinstance(result, dict):
            changed = self._changed_ids(result)
            if changed:
                self.skus_changed.emit(changed)
            schedule = ""
            if result.get("band_first_scheduled_kst"):
                first = str(result["band_first_scheduled_kst"]).replace("T", " ")
                schedule = f" · 첫 예약 {first[:16]}"
            reconcile = result.get("band_reconcile")
            reconcile_text = ""
            if isinstance(reconcile, dict):
                reconcile_text = (
                    f" · 밴드완료 {len(reconcile.get('os_marked_sold', ()))}건"
                    f" · 번개숨김 {len(reconcile.get('bunjang_hidden', ()))}건"
                )
            bunjang_summary = str(
                result.get("bunjang_summary")
                or (
                    f"번개 반영 {result.get('bunjang_applied_count', 0)}건 / "
                    f"미반영 {result.get('bunjang_failed_count', 0)}건"
                )
            )
            self.status_label.setText("원클릭 완료")
            self.status_message.emit(
                "원클릭 급매 채널링 완료 · "
                f"{bunjang_summary} · "
                f"밴드 예약 {result.get('band_queued_count', 0)}건 · "
                f"실패 {result.get('bunjang_failed_count', 0)}건"
                f"{reconcile_text}"
                f"{schedule}"
            )


__all__ = ["CashflowLiquidationView"]
