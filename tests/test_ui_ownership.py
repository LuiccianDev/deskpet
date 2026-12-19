import importlib
import sys
import types
from pathlib import Path

import pytest

from deskpet.bridge import BridgeCallbacks, BridgeServer
from deskpet.models import PetManifest, PetPack


def _dummy_packs(tmp_path: Path) -> dict[str, PetPack]:
    root = tmp_path / "amber"
    root.mkdir(exist_ok=True)
    sprite = root / "spritesheet.webp"
    if not sprite.exists():
        sprite.write_bytes(b"")
    manifest = PetManifest(
        id="amber",
        display_name="Amber",
        description="Test pet",
        sprite_version_number=2,
        spritesheet_path="spritesheet.webp",
    )
    return {"amber": PetPack(root_dir=root, manifest=manifest, spritesheet_file=sprite)}


def _install_qt_stubs(monkeypatch):
    """Install minimal PySide6 stubs so ui.py ownership logic can be tested headlessly."""

    class _FakeSignalInstance:
        def __init__(self) -> None:
            self.slots: list = []

        def connect(self, fn) -> None:
            self.slots.append(fn)

        def emit(self, *args) -> None:
            for fn in list(self.slots):
                fn(*args)

    class _FakeSignal:
        def __init__(self, *_types) -> None:
            self._name = ""

        def __set_name__(self, _owner, name: str) -> None:
            self._name = f"__sig_{name}"

        def __get__(self, obj, _objtype=None):
            if obj is None:
                return self
            inst = obj.__dict__.get(self._name)
            if inst is None:
                inst = _FakeSignalInstance()
                obj.__dict__[self._name] = inst
            return inst

    class _FakeRect:
        def right(self) -> int:
            return 1920

        def bottom(self) -> int:
            return 1080

        def left(self) -> int:
            return 0

    class _FakeScreen:
        def availableGeometry(self) -> _FakeRect:
            return _FakeRect()

    class _FakeQObject:
        def __init__(self, parent=None) -> None:
            self._parent = parent

    class _FakeQTimer(_FakeQObject):
        def __init__(self, parent=None) -> None:
            super().__init__(parent)
            self.timeout = _FakeSignalInstance()
            self.started_with: list[int] = []

        def setSingleShot(self, _flag: bool) -> None:
            pass

        def start(self, ms: int) -> None:
            self.started_with.append(ms)

        def stop(self) -> None:
            pass

    class _FakeQWidget(_FakeQObject):
        def __init__(self) -> None:
            super().__init__()
            self.shown = False

        def setWindowFlags(self, _flags) -> None:
            pass

        def setAttribute(self, _attr, _val) -> None:
            pass

        def setFixedSize(self, _w: int, _h: int) -> None:
            pass

        def move(self, _x: int, _y: int) -> None:
            pass

        def update(self) -> None:
            pass

        def show(self) -> None:
            self.shown = True

        def close(self) -> None:
            pass

    class _FakeQSize:
        def __init__(self, width: int, height: int) -> None:
            self._w = width
            self._h = height

        def isValid(self) -> bool:
            return self._w > 0 and self._h > 0

        def width(self) -> int:
            return self._w

        def height(self) -> int:
            return self._h

    class _FakeQByteArray:
        def __init__(self, data: bytes = b"") -> None:
            self._data = data

    class _FakeQIODeviceBase:
        class OpenModeFlag:
            ReadOnly = 1

    class _FakeQBuffer:
        def __init__(self, data: _FakeQByteArray | None = None) -> None:
            self._data = data

        def open(self, _mode: int) -> bool:
            return True

        def close(self) -> None:
            pass

    class _FakeQImage:
        def isNull(self) -> bool:
            return False

    class _FakeQImageReader:
        def __init__(self, _device: object, _fmt: object = None) -> None:
            self._device = _device
            self._fmt = _fmt

        def setDecideFormatFromContent(self, _enabled: bool) -> None:
            pass

        def canRead(self) -> bool:
            return True

        def size(self) -> _FakeQSize:
            return _FakeQSize(1536, 2288)

        def setClipRect(self, _rect: object) -> None:
            pass

        def read(self) -> _FakeQImage:
            return _FakeQImage()

        def errorString(self) -> str:
            return ""

    class _FakeQPixmap:
        def __init__(self, *_args) -> None:
            pass

        @classmethod
        def fromImage(cls, _img: object) -> "_FakeQPixmap":
            return cls()

        def isNull(self) -> bool:
            return False

    class _FakeQPixmapCache:
        @staticmethod
        def clear() -> None:
            pass

    class _FakeQApplication:
        instances: list["_FakeQApplication"] = []

        def __init__(self, _argv) -> None:
            self.aboutToQuit = _FakeSignalInstance()
            self.exec_called = False
            _FakeQApplication.instances.append(self)

        @classmethod
        def primaryScreen(cls) -> _FakeScreen:
            return _FakeScreen()

        def exec(self) -> int:
            self.exec_called = True
            return 0

    class _FakeQt:
        class WindowType:
            FramelessWindowHint = 1
            WindowStaysOnTopHint = 2
            Tool = 4

        class WidgetAttribute:
            WA_TranslucentBackground = 1

        class AlignmentFlag:
            AlignCenter = 1

        class MouseButton:
            LeftButton = 1
            RightButton = 2

    qtcore = types.ModuleType("PySide6.QtCore")
    qtcore.QBuffer = _FakeQBuffer
    qtcore.QByteArray = _FakeQByteArray
    qtcore.QIODeviceBase = _FakeQIODeviceBase
    qtcore.QObject = _FakeQObject
    qtcore.QPoint = object
    qtcore.QRect = lambda *_args, **_kwargs: object()
    qtcore.Qt = _FakeQt
    qtcore.QTimer = _FakeQTimer
    qtcore.Signal = _FakeSignal

    qtgui = types.ModuleType("PySide6.QtGui")
    qtgui.QAction = object
    qtgui.QActionGroup = object
    qtgui.QColor = object
    qtgui.QImageReader = _FakeQImageReader
    qtgui.QPainter = object
    qtgui.QPixmap = _FakeQPixmap
    qtgui.QPixmapCache = _FakeQPixmapCache

    qtwidgets = types.ModuleType("PySide6.QtWidgets")
    qtwidgets.QApplication = _FakeQApplication
    qtwidgets.QMenu = object
    qtwidgets.QWidget = _FakeQWidget

    pyside6 = types.ModuleType("PySide6")
    pyside6.QtCore = qtcore
    pyside6.QtGui = qtgui
    pyside6.QtWidgets = qtwidgets

    monkeypatch.setitem(sys.modules, "PySide6", pyside6)
    monkeypatch.setitem(sys.modules, "PySide6.QtCore", qtcore)
    monkeypatch.setitem(sys.modules, "PySide6.QtGui", qtgui)
    monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", qtwidgets)
    monkeypatch.delitem(sys.modules, "deskpet.ui", raising=False)
    ui_mod = importlib.import_module("deskpet.ui")
    return ui_mod, _FakeQApplication


def test_run_app_exits_cleanly_when_existing_deskpet_bridge_owns_port(tmp_path: Path, monkeypatch):
    ui_mod, fake_app_cls = _install_qt_stubs(monkeypatch)
    packs = _dummy_packs(tmp_path)

    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: True,
        get_status=lambda: {"ok": True, "petId": "amber", "state": "idle", "agentBusy": False},
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        code = ui_mod.run_app(packs, "amber", hook_port=server.port, enable_bridge=True)
        assert code == 0
        assert fake_app_cls.instances == []
    finally:
        server.stop()


def test_pet_window_aborts_on_bind_race_when_another_deskpet_binds_first(
    tmp_path: Path, monkeypatch
):
    ui_mod, fake_app_cls = _install_qt_stubs(monkeypatch)
    packs = _dummy_packs(tmp_path)

    # Simulate a startup race: pre-launch probe sees nothing, BridgeServer.start() fails,
    # and the follow-up re-probe inside PetWindow.__init__ sees the winning deskpet bridge.
    probe_results = iter(
        [
            None,
            {"ok": True, "petId": "amber", "state": "idle", "agentBusy": False},
        ]
    )
    monkeypatch.setattr(ui_mod, "probe_bridge", lambda _port: next(probe_results))
    monkeypatch.setattr(ui_mod, "load_state_snapshot", lambda _path: None)
    monkeypatch.setattr(ui_mod.BridgeServer, "start", lambda _self: False)

    code = ui_mod.run_app(packs, "amber", hook_port=47891, enable_bridge=True)
    assert code == 0
    assert len(fake_app_cls.instances) == 1
    assert fake_app_cls.instances[0].exec_called is False


def test_pet_window_keeps_running_without_bridge_when_non_deskpet_occupies_port(
    tmp_path: Path, monkeypatch
):
    ui_mod, fake_app_cls = _install_qt_stubs(monkeypatch)
    packs = _dummy_packs(tmp_path)

    # Non-deskpet service responds with a non-deskpet health payload.
    monkeypatch.setattr(ui_mod, "probe_bridge", lambda _port: {"status": "UP"})
    monkeypatch.setattr(ui_mod, "load_state_snapshot", lambda _path: None)
    monkeypatch.setattr(ui_mod.BridgeServer, "start", lambda _self: False)

    window = ui_mod.PetWindow(packs, "amber", hook_port=47891, enable_bridge=True)
    assert window._bridge is None

    code = ui_mod.run_app(packs, "amber", hook_port=47891, enable_bridge=True)
    assert code == 0
    assert len(fake_app_cls.instances) == 1
    assert fake_app_cls.instances[0].exec_called is True


def test_run_app_no_bridge_skips_probe_and_bind(tmp_path: Path, monkeypatch):
    ui_mod, fake_app_cls = _install_qt_stubs(monkeypatch)
    packs = _dummy_packs(tmp_path)

    def _fail_probe(_port: int):
        pytest.fail("probe_bridge should not be called when enable_bridge=False")

    def _fail_start(_self) -> bool:
        pytest.fail("BridgeServer.start should not be called when enable_bridge=False")

    monkeypatch.setattr(ui_mod, "probe_bridge", _fail_probe)
    monkeypatch.setattr(ui_mod.BridgeServer, "start", _fail_start)

    code = ui_mod.run_app(packs, "amber", hook_port=47891, enable_bridge=False)
    assert code == 0
    assert len(fake_app_cls.instances) == 1
    assert fake_app_cls.instances[0].exec_called is True
