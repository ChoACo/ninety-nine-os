"""PR-83: Mini HUD dynamic active-task gauge (with store badge) & Settings HUD opacity slider."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path


def _install_pyqt6_stub(monkeypatch) -> None:
    """Install a lightweight PyQt6 stub so HUD widgets can be exercised headlessly."""

    class _SignalInstance:
        def __init__(self) -> None:
            self._slots: list[object] = []

        def connect(self, fn: object) -> None:
            self._slots.append(fn)

        def disconnect(self, fn: object) -> None:
            if fn in self._slots:
                self._slots.remove(fn)

        def emit(self, *args: object) -> None:
            for slot in list(self._slots):
                if callable(slot):
                    slot(*args)

    class _SignalDescriptor:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self._name = ""

        def __set_name__(self, owner: type, name: str) -> None:
            self._name = f"_sig_{name}"

        def __get__(self, obj: object, objtype: type | None = None) -> object:
            if obj is None:
                return self
            sig = obj.__dict__.get(self._name)
            if sig is None:
                sig = _SignalInstance()
                obj.__dict__[self._name] = sig
            return sig

    class _Flag:
        def __init__(self, value: int = 1) -> None:
            self.value = value

        def __or__(self, other: object) -> _Flag:
            return _Flag(self.value | getattr(other, "value", 0))

        def __ror__(self, other: object) -> _Flag:
            return _Flag(getattr(other, "value", 0) | self.value)

        def __and__(self, other: object) -> _Flag:
            return _Flag(self.value & getattr(other, "value", 0))

        def __invert__(self) -> _Flag:
            return _Flag(~self.value)

        def __eq__(self, other: object) -> bool:
            return isinstance(other, _Flag) and self.value == other.value

    class _EnumNS:
        def __getattr__(self, name: str) -> _Flag:
            return _Flag(abs(hash(name)) % 1024 + 1)

    class _Qt:
        WindowType = _EnumNS()
        WidgetAttribute = _EnumNS()
        CursorShape = _EnumNS()
        MouseButton = _EnumNS()
        Orientation = _EnumNS()
        AlignmentFlag = _EnumNS()
        TextInteractionFlag = _EnumNS()
        WindowState = _EnumNS()
        Key = _EnumNS()
        ScrollBarPolicy = _EnumNS()
        ItemDataRole = _EnumNS()
        FocusPolicy = _EnumNS()
        AspectRatioMode = _EnumNS()
        TransformationMode = _EnumNS()

    class _Widget:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self._visible = True
            self._opacity = 1.0
            self._size = (0, 0)
            self._style = ""
            self._text = ""
            self._props: dict[str, object] = {}
            self._blocked = False
            self._children: list[object] = []
            self._parent = None
            self.clicked = _SignalInstance()
            self.toggled = _SignalInstance()
            self.valueChanged = _SignalInstance()

        def setWindowFlags(self, _f: object) -> None:
            pass

        def setWindowTitle(self, _t: str) -> None:
            pass

        def setObjectName(self, _n: str) -> None:
            pass

        def setAttribute(self, _a: object, _v: bool = True) -> None:
            pass

        def setWindowOpacity(self, v: float) -> None:
            self._opacity = float(v)

        def windowOpacity(self) -> float:
            return self._opacity

        def setMouseTracking(self, _v: bool) -> None:
            pass

        def setFixedSize(self, w: int, h: int) -> None:
            self._size = (w, h)

        def width(self) -> int:
            return self._size[0]

        def height(self) -> int:
            return self._size[1]

        def setFixedHeight(self, _h: int) -> None:
            pass

        def setMinimumWidth(self, _w: int) -> None:
            pass

        def setMinimumHeight(self, _h: int) -> None:
            pass

        def setMaximumHeight(self, _h: int) -> None:
            pass

        def setStyleSheet(self, s: str) -> None:
            self._style = s

        def styleSheet(self) -> str:
            return self._style

        def setProperty(self, k: str, v: object) -> None:
            self._props[k] = v

        def setCursor(self, _c: object) -> None:
            pass

        def setToolTip(self, _t: str) -> None:
            pass

        def setWordWrap(self, _v: bool) -> None:
            pass

        def setVisible(self, v: bool) -> None:
            self._visible = bool(v)

        def isVisible(self) -> bool:
            return self._visible

        def setText(self, t: str) -> None:
            self._text = t

        def text(self) -> str:
            return self._text

        def setAlignment(self, _a: object) -> None:
            pass

        def setParent(self, p: object) -> None:
            self._parent = p

        def deleteLater(self) -> None:
            pass

        def blockSignals(self, b: bool) -> bool:
            prev = self._blocked
            self._blocked = bool(b)
            return prev

        def hide(self) -> None:
            self._visible = False

        def show(self) -> None:
            self._visible = True

        def close(self) -> bool:
            return True

        def enterEvent(self, _e: object) -> None:
            pass

        def leaveEvent(self, _e: object) -> None:
            pass

        def showEvent(self, _e: object) -> None:
            pass

        def findChildren(self, _cls: object) -> list[object]:
            return []

    class _Label(_Widget):
        def __init__(self, text: str = "", *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self._text = text

        def textInteractionFlags(self) -> _Flag:
            return _Flag(0)

        def setTextInteractionFlags(self, _f: object) -> None:
            pass

    class _PushButton(_Widget):
        def __init__(self, text: str = "", *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self._text = text

        def setEnabled(self, _v: bool) -> None:
            pass

    class _ProgressBar(_Widget):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self._min = 0
            self._max = 100
            self._val = 0

        def setTextVisible(self, _v: bool) -> None:
            pass

        def setRange(self, lo: int, hi: int) -> None:
            self._min = lo
            self._max = hi

        def setValue(self, v: int) -> None:
            self._val = v

        def value(self) -> int:
            return self._val

    class _Slider(_Widget):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self._min = 0
            self._max = 100
            self._val = 0

        def setRange(self, lo: int, hi: int) -> None:
            self._min = lo
            self._max = hi

        def setSingleStep(self, _s: int) -> None:
            pass

        def setPageStep(self, _s: int) -> None:
            pass

        def setValue(self, v: int) -> None:
            self._val = int(v)
            if not self._blocked:
                self.valueChanged.emit(self._val)

        def value(self) -> int:
            return self._val

    class _Layout:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.items: list[object] = []

        def setContentsMargins(self, *args: object) -> None:
            pass

        def setSpacing(self, _s: int) -> None:
            pass

        def addWidget(self, w: object, *args: object) -> None:
            self.items.append(w)

        def removeWidget(self, w: object) -> None:
            if w in self.items:
                self.items.remove(w)

        def addLayout(self, layout: object, *args: object) -> None:
            self.items.append(layout)

        def addStretch(self, *args: object) -> None:
            pass

        def addRow(self, *args: object) -> None:
            self.items.append(args)

    class _Frame(_Widget):
        Shape = _EnumNS()

        def setFrameShape(self, _s: object) -> None:
            pass

    class _ScrollArea(_Frame):
        def setWidgetResizable(self, _v: bool) -> None:
            pass

        def setWidget(self, _w: object) -> None:
            pass

    class _CheckBox(_Widget):
        def __init__(self, text: str = "", *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self._text = text
            self._checked = False

        def setChecked(self, v: bool) -> None:
            self._checked = bool(v)

        def isChecked(self) -> bool:
            return self._checked

    class _LineEdit(_Widget):
        EchoMode = _EnumNS()

        def __init__(self, text: str = "", *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self._text = text
            self.editingFinished = _SignalInstance()

        def setEchoMode(self, _m: object) -> None:
            pass

        def setPlaceholderText(self, _t: str) -> None:
            pass

    class _PlainTextEdit(_Widget):
        def setPlaceholderText(self, _t: str) -> None:
            pass

        def setPlainText(self, t: str) -> None:
            self._text = t

        def toPlainText(self) -> str:
            return self._text

    class _ComboBox(_Widget):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self._items: list[tuple[str, object]] = []
            self._idx = 0

        def addItem(self, label: str, data: object = None) -> None:
            self._items.append((label, data))

        def findData(self, data: object) -> int:
            for i, (_l, d) in enumerate(self._items):
                if d == data:
                    return i
            return -1

        def setCurrentIndex(self, idx: int) -> None:
            self._idx = idx

        def currentData(self) -> object:
            return self._items[self._idx][1] if self._items else None

    class _App:
        @staticmethod
        def primaryScreen() -> None:
            return None

        @staticmethod
        def instance() -> None:
            return None

    qtcore = types.ModuleType("PyQt6.QtCore")
    qtcore.QEvent = object
    qtcore.QPoint = object
    qtcore.QTimer = _Widget
    qtcore.QThread = _Widget
    qtcore.QUrl = object
    qtcore.Qt = _Qt
    qtcore.pyqtSignal = _SignalDescriptor

    qtgui = types.ModuleType("PyQt6.QtGui")
    qtgui.QMouseEvent = object
    qtgui.QDesktopServices = object

    qtwidgets = types.ModuleType("PyQt6.QtWidgets")
    qtwidgets.QApplication = _App
    qtwidgets.QFrame = _Frame
    qtwidgets.QHBoxLayout = _Layout
    qtwidgets.QVBoxLayout = _Layout
    qtwidgets.QFormLayout = _Layout
    qtwidgets.QLabel = _Label
    qtwidgets.QProgressBar = _ProgressBar
    qtwidgets.QPushButton = _PushButton
    qtwidgets.QWidget = _Widget
    qtwidgets.QSlider = _Slider
    qtwidgets.QCheckBox = _CheckBox
    qtwidgets.QComboBox = _ComboBox
    qtwidgets.QFileDialog = _Widget
    qtwidgets.QLineEdit = _LineEdit
    qtwidgets.QMessageBox = _Widget
    qtwidgets.QPlainTextEdit = _PlainTextEdit
    qtwidgets.QScrollArea = _ScrollArea

    pyqt6 = types.ModuleType("PyQt6")
    pyqt6.QtCore = qtcore
    pyqt6.QtGui = qtgui
    pyqt6.QtWidgets = qtwidgets

    monkeypatch.setitem(sys.modules, "PyQt6", pyqt6)
    monkeypatch.setitem(sys.modules, "PyQt6.QtCore", qtcore)
    monkeypatch.setitem(sys.modules, "PyQt6.QtGui", qtgui)
    monkeypatch.setitem(sys.modules, "PyQt6.QtWidgets", qtwidgets)
    sys.modules.pop("nnos.hud.widgets.mini_hud_overlay", None)
    sys.modules.pop("nnos.hud.views.settings_view", None)


def test_shell_mini_hud_idle_has_no_gauge_and_dynamically_adds_store_labeled_gauges(
    monkeypatch,
) -> None:
    _install_pyqt6_stub(monkeypatch)
    mod = importlib.import_module("nnos.hud.widgets.mini_hud_overlay")
    hud = mod.ShellMiniHudOverlay()

    # No permanent autonomous progress bar when idle
    assert not hasattr(hud, "progress_bar")
    assert hud.active_tasks_container.isVisible() is False
    assert hud._active_task_rows == []

    # Expand while idle -> compact idle expanded height
    hud.toggle_expanded()
    assert hud.height() == hud.EXPANDED_IDLE_HEIGHT

    # Single active task on Damine -> dynamically adds 1 gauge row with 다미네 badge
    hud.update_state(
        active_tasks=[
            {
                "store_id": "damine",
                "store_name": "다미네",
                "label": "밴드 업로드 중",
                "value": 3,
                "total": 10,
            }
        ]
    )
    assert hud.active_tasks_container.isVisible() is True
    assert len(hud._active_task_rows) == 1
    assert hud.height() == hud.EXPANDED_IDLE_HEIGHT + hud.ACTIVE_TASK_ROW_HEIGHT
    assert "[다미네] 밴드 업로드 중 30%" in hud.status_label.text()
    _row, pct_label, bar = hud._active_task_rows[0]
    assert pct_label.text() == "30% (3/10)"
    assert bar.value() == 3

    # Dual-store concurrent tasks -> dynamically expands to 2 rows (나인티나인 + 다미네)
    hud.update_state(
        active_tasks=[
            {
                "store_id": "ninety_nine",
                "store_name": "나인티나인",
                "label": "번장 동기화",
                "value": 5,
                "total": 20,
            },
            {
                "store_id": "damine",
                "store_name": "다미네",
                "label": "21:00 마감 장전 중",
                "value": 0,
                "total": 0,
            },
        ]
    )
    assert len(hud._active_task_rows) == 2
    assert hud.height() == hud.EXPANDED_IDLE_HEIGHT + 2 * hud.ACTIVE_TASK_ROW_HEIGHT
    assert "나인티나인·다미네" in hud.status_label.text()
    assert "2건" in hud.status_label.text()

    # Tasks finish -> dynamic gauge rows removed and container hidden
    hud.update_state(active_tasks=[])
    assert hud.active_tasks_container.isVisible() is False
    assert hud._active_task_rows == []
    assert hud.height() == hud.EXPANDED_IDLE_HEIGHT


def test_shell_mini_hud_opacity_clamping_and_hover_behavior(monkeypatch) -> None:
    _install_pyqt6_stub(monkeypatch)
    mod = importlib.import_module("nnos.hud.widgets.mini_hud_overlay")
    hud = mod.ShellMiniHudOverlay()

    assert hud.opacity_percent() == 80
    assert hud.set_opacity_percent(55) == 55
    assert abs(hud.windowOpacity() - 0.55) < 1e-6

    hud.enterEvent(None)
    assert abs(hud.windowOpacity() - 0.69) < 1e-6

    hud.leaveEvent(None)
    assert abs(hud.windowOpacity() - 0.55) < 1e-6

    assert hud.set_opacity_percent(10) == 30
    assert hud.set_opacity_percent(150) == 100


def test_settings_view_hud_opacity_slider_persists_and_emits(
    monkeypatch, tmp_path: Path
) -> None:
    _install_pyqt6_stub(monkeypatch)
    # Stub design_system to avoid pulling full PyQt6 style helpers
    ds_mod = types.ModuleType("nnos.hud.widgets.design_system")
    ds_mod.PAGE_MARGINS = (0, 0, 0, 0)
    ds_mod.SECTION_SPACING = 8
    ds_mod.make_page_header = lambda title: sys.modules["PyQt6.QtWidgets"].QLabel(title)
    ds_mod.style_surface_card = lambda _w: None
    monkeypatch.setitem(sys.modules, "nnos.hud.widgets.design_system", ds_mod)

    from nnos.config.paths import StorageConfig

    storage = StorageConfig.load(app_root=tmp_path)
    class _MemoryStore:
        def __init__(self) -> None:
            self._data: dict[str, str] = {}

        def get(self, key: str) -> str:
            return self._data.get(key, "")

        def set(self, key: str, value: str) -> None:
            self._data[key] = value

    secrets = _MemoryStore()

    settings_mod = importlib.import_module("nnos.hud.views.settings_view")
    view = settings_mod.SettingsView(storage, secrets, defer_login_status=True)

    assert view.get_hud_opacity_percent() == 80
    assert view.hud_opacity_slider.value() == 80
    assert view.hud_opacity_value_label.text() == "80%"

    emitted: list[int] = []
    view.hud_opacity_changed.connect(emitted.append)

    view.hud_opacity_slider.setValue(60)
    assert emitted == [60]
    assert view.hud_opacity_value_label.text() == "60%"
    assert secrets.get("mini_hud_opacity_pct") == "60"

    # Programmatic sync across store tabs must NOT re-emit signal
    view.set_hud_opacity_percent(75)
    assert emitted == [60]
    assert view.hud_opacity_slider.value() == 75
    assert view.hud_opacity_value_label.text() == "75%"


def test_app_source_wires_dynamic_tasks_and_hud_opacity() -> None:
    app_src = Path("src/nnos/hud/app.py").read_text(encoding="utf-8")
    mixin_src = Path("src/nnos/hud/app_tasks_mixin.py").read_text(encoding="utf-8")
    assert "def get_active_hud_tasks(self)" in mixin_src
    assert "def _apply_hud_opacity(self, percent: int)" in app_src
    assert "window.settings.hud_opacity_changed.connect(self._apply_hud_opacity)" in app_src
    assert "active_tasks=active_tasks" in app_src
