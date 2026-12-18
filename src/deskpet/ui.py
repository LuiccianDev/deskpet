"""PySide6 transparent always-on-top desktop pet window."""

from __future__ import annotations

import contextlib
import sys
from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QImageReader,
    QPainter,
    QPixmap,
    QPixmapCache,
)
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from deskpet.behavior import PetController
from deskpet.bridge import (
    BridgeCallbacks,
    BridgeServer,
    is_deskpet_bridge_health,
    probe_bridge,
)
from deskpet.hooks import (
    DEFAULT_BRIDGE_PORT,
    default_state_file,
    load_state_snapshot,
    update_state_snapshot,
)
from deskpet.models import ANIMATIONS, CELL_HEIGHT, CELL_WIDTH, PetPack, PetState
from deskpet.theme import bubble_colors, build_menu_stylesheet, load_ide_theme

DEFAULT_ROW_CACHE_SIZE = 2
UI_STATE_LOCK_TIMEOUT_S = 0.05


def _row_clip_rect(state: PetState) -> QRect:
    """Compute the atlas clip rectangle for a single animation state's active frames."""
    spec = ANIMATIONS[state]
    return QRect(
        0,
        spec.row * CELL_HEIGHT,
        len(spec.frame_times_ms) * CELL_WIDTH,
        CELL_HEIGHT,
    )


class BridgeAlreadyRunningError(RuntimeError):
    """Raised when another deskpet instance already owns the configured bridge port."""


class _BridgeSignals(QObject):
    event_received = Signal(object, str, bool, str)
    character_requested = Signal(str)
    quit_requested = Signal()


class PetWindow(QWidget):
    """Frameless transparent desktop pet window backed by PetController."""

    def __init__(
        self,
        packs: dict[str, PetPack],
        initial_pet_id: str,
        *,
        auto_life: bool = True,
        hook_port: int = DEFAULT_BRIDGE_PORT,
        enable_bridge: bool = True,
        row_cache_size: int = DEFAULT_ROW_CACHE_SIZE,
    ) -> None:
        super().__init__()
        self._packs = packs
        self._pet_id = initial_pet_id
        self._controller = PetController(auto_life=auto_life)
        self._signals = _BridgeSignals(self)
        self._signals.event_received.connect(self._handle_bridge_event)
        self._signals.character_requested.connect(self._handle_bridge_character)
        self._signals.quit_requested.connect(self.close)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(240, 270)

        screen_geo = QApplication.primaryScreen().availableGeometry()
        self.move(screen_geo.right() - 264, screen_geo.bottom() - 294)

        self._spritesheet_path: Path | None = None
        self._row_cache_max_size = max(1, row_cache_size)
        self._row_cache: OrderedDict[PetState, QPixmap] = OrderedDict()
        self._failed_rows: set[PetState] = set()
        self._variant_paths: dict[tuple[str, str], Path] = {}
        self._variant_sheets: OrderedDict[tuple[str, str], QPixmap] = OrderedDict()
        self._failed_variants: set[tuple[str, str]] = set()
        self.select_pet(initial_pet_id, persist=False)

        self._drag_offset: QPoint | None = None
        self._last_drag_pos: QPoint | None = None
        self._drag_moved = False
        self._always_on_top = True

        self._bridge: BridgeServer | None = None
        if enable_bridge:
            snap = load_state_snapshot(default_state_file())
            if snap is not None and snap.agent_busy:
                self._controller.apply_external_event(
                    snap.state,
                    snap.message,
                    agent_busy=snap.agent_busy,
                    trigger=snap.trigger,
                )
            callbacks = BridgeCallbacks(
                on_event=self._emit_bridge_event,
                on_character=self._emit_character_request,
                get_status=self._bridge_status,
                on_quit=self._emit_quit_request,
                on_trigger_event=self._emit_bridge_event,
            )
            server = BridgeServer(callbacks, port=hook_port)
            if server.start():
                self._bridge = server
            elif is_deskpet_bridge_health(probe_bridge(hook_port)):
                raise BridgeAlreadyRunningError(
                    f"Another deskpet instance already owns bridge port {hook_port}"
                )

        self._anim_timer = QTimer(self)
        self._anim_timer.timeout.connect(self._advance_frame)
        self._anim_timer.start(self._controller.current_frame_duration_ms())

        self._bubble_timer = QTimer(self)
        self._bubble_timer.setSingleShot(True)
        self._bubble_timer.timeout.connect(self._clear_bubble)
        if self._controller.bubble_text:
            self._bubble_timer.start(2500)

        self._walk_timer = QTimer(self)
        self._walk_timer.timeout.connect(self._step_walk)
        self._walk_timer.start(30)

        self._mood_timer = QTimer(self)
        self._mood_timer.timeout.connect(self._pick_autonomous_mood)
        self._mood_timer.start(self._controller.next_mood_delay_ms())

    def _emit_bridge_event(
        self, state: PetState, message: str, agent_busy: bool, trigger: str = ""
    ) -> None:
        with contextlib.suppress(RuntimeError):
            self._signals.event_received.emit(state, message, agent_busy, trigger)

    def _emit_character_request(self, pet_id: str) -> bool:
        if pet_id not in self._packs:
            return False
        try:
            self._signals.character_requested.emit(pet_id)
        except RuntimeError:
            return False
        return True

    def _emit_quit_request(self) -> None:
        with contextlib.suppress(RuntimeError):
            self._signals.quit_requested.emit()

    def _bridge_status(self) -> dict:
        return {
            "ok": True,
            "service": "deskpet",
            "petId": self._pet_id,
            "state": self._controller.state.value,
            "agentBusy": self._controller.agent_busy,
        }

    def _handle_bridge_event(
        self, state: PetState, message: str, agent_busy: bool, trigger: str = ""
    ) -> None:
        self._controller.apply_external_event(
            state, message, agent_busy=agent_busy, trigger=trigger
        )
        self._sync_after_transition()

    def _handle_bridge_character(self, pet_id: str) -> None:
        self.select_pet(pet_id, persist=False)

    def stop_bridge(self) -> None:
        if self._bridge is not None:
            self._bridge.stop()
            self._bridge = None

    def closeEvent(self, event) -> None:
        self.stop_bridge()
        self._clear_sprite_caches()
        super().closeEvent(event)

    def _clear_sprite_caches(self) -> None:
        self._row_cache.clear()
        self._variant_sheets.clear()
        self._variant_paths.clear()
        self._failed_rows.clear()
        self._failed_variants.clear()
        self._spritesheet_path = None
        QPixmapCache.clear()

    def _decode_row_pixmap(self, state: PetState) -> QPixmap | None:
        if self._spritesheet_path is None:
            return None
        reader = QImageReader(str(self._spritesheet_path))
        reader.setClipRect(_row_clip_rect(state))
        image = reader.read()
        if image.isNull():
            print(
                f"Warning: failed to load spritesheet row '{state.value}' for pet "
                f"'{self._pet_id}' at {self._spritesheet_path}: {reader.errorString()}",
                file=sys.stderr,
            )
            return None
        pixmap = QPixmap.fromImage(image)
        if pixmap.isNull():
            print(
                f"Warning: failed to convert spritesheet row '{state.value}' for pet "
                f"'{self._pet_id}' at {self._spritesheet_path}",
                file=sys.stderr,
            )
            return None
        return pixmap

    def _get_row_pixmap(self, state: PetState) -> QPixmap | None:
        cached = self._row_cache.get(state)
        if cached is not None:
            self._row_cache.move_to_end(state)
            return cached
        if state in self._failed_rows:
            return None
        pixmap = self._decode_row_pixmap(state)
        if pixmap is None:
            self._failed_rows.add(state)
            return None
        while len(self._row_cache) >= self._row_cache_max_size:
            self._row_cache.popitem(last=False)
        self._row_cache[state] = pixmap
        return pixmap

    def _get_variant_pixmap(self, state_key: str, variant_id: str) -> QPixmap | None:
        key = (state_key, variant_id)
        cached = self._variant_sheets.get(key)
        if cached is not None:
            self._variant_sheets.move_to_end(key)
            return cached
        if key in self._failed_variants:
            return None
        vpath = self._variant_paths.get(key)
        if vpath is None:
            return None
        reader = QImageReader(str(vpath))
        image = reader.read()
        if image.isNull():
            self._failed_variants.add(key)
            return None
        pixmap = QPixmap.fromImage(image)
        if pixmap.isNull():
            self._failed_variants.add(key)
            return None
        while len(self._variant_sheets) >= self._row_cache_max_size:
            self._variant_sheets.popitem(last=False)
        self._variant_sheets[key] = pixmap
        return pixmap

    def select_pet(self, pet_id: str, *, persist: bool = True) -> None:
        pack = self._packs[pet_id]
        self._clear_sprite_caches()
        self._pet_id = pet_id
        self._spritesheet_path = pack.spritesheet_file
        self._controller.set_variants(pack.manifest.variants)
        root_resolved = pack.root_dir.resolve()
        for state_key, variants in pack.manifest.variants.items():
            for var in variants:
                vpath = (root_resolved / var.path).resolve()
                if vpath.is_relative_to(root_resolved) and vpath.is_file():
                    self._variant_paths[(state_key, var.id)] = vpath
        self._get_row_pixmap(self._controller.state)
        if persist and self._bridge is not None:
            with contextlib.suppress(OSError):
                update_state_snapshot(
                    default_state_file(),
                    pet_id=pet_id,
                    source="desktop",
                    lock_timeout_s=UI_STATE_LOCK_TIMEOUT_S,
                )
        self.update()

    def _apply_state(self, state: PetState, message: str | None = None) -> None:
        self._controller.set_manual_state(state, message)
        self._sync_after_transition()

    def _sync_after_transition(self) -> None:
        self._anim_timer.start(self._controller.current_frame_duration_ms())
        if self._controller.bubble_text:
            self._bubble_timer.start(2500)
        else:
            self._bubble_timer.stop()
        self.update()

    def _advance_frame(self) -> None:
        next_ms = self._controller.advance_frame()
        self._anim_timer.start(next_ms)
        self.update()

    def _clear_bubble(self) -> None:
        self._controller.clear_bubble()
        self._anim_timer.start(self._controller.current_frame_duration_ms())
        self.update()

    def _step_walk(self) -> None:
        if self._controller.walk_velocity == 0 or self._drag_offset is not None:
            return
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        step = self._controller.step_walk(self.x(), self.width(), geo.left(), geo.right())
        self.move(step.x, self.y())
        if step.state_changed:
            self._sync_after_transition()

    def _pick_autonomous_mood(self) -> None:
        self._mood_timer.start(self._controller.next_mood_delay_ms())
        chosen = self._controller.pick_autonomous_mood(is_dragging=self._drag_offset is not None)
        if chosen is not None:
            self._sync_after_transition()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        bubble = self._controller.bubble_text
        if bubble:
            bg_hex, border_hex, fg_hex = bubble_colors(load_ide_theme())
            bg_color = QColor(bg_hex)
            bg_color.setAlpha(242)
            painter.setPen(QColor(border_hex))
            painter.setBrush(bg_color)
            rect = QRect(34, 10, 172, 28)
            painter.drawRoundedRect(rect, 4, 4)
            painter.setPen(QColor(fg_hex))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, bubble)

        active_var = self._controller.active_variant
        source_pix = (
            self._get_variant_pixmap(self._controller.state.value, active_var)
            if active_var is not None
            else None
        )
        if source_pix is None:
            source_pix = self._get_row_pixmap(self._controller.state)
        if source_pix is None or source_pix.isNull():
            return
        src = QRect(
            self._controller.frame_index * CELL_WIDTH,
            0,
            CELL_WIDTH,
            CELL_HEIGHT,
        )
        dst = QRect(
            (self.width() - CELL_WIDTH) // 2,
            self.height() - CELL_HEIGHT - 6,
            CELL_WIDTH,
            CELL_HEIGHT,
        )
        painter.drawPixmap(dst, source_pix, src)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            gpos = event.globalPosition().toPoint()
            self._drag_offset = gpos - self.frameGeometry().topLeft()
            self._last_drag_pos = gpos
            self._drag_moved = False
        elif event.button() == Qt.MouseButton.RightButton:
            self._open_menu(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is None:
            return
        gpos = event.globalPosition().toPoint()
        self._drag_moved = True
        if self._last_drag_pos is not None:
            delta = (gpos - self._last_drag_pos).manhattanLength()
            if self._controller.on_drag_speed(delta):
                self._sync_after_transition()
        self._last_drag_pos = gpos
        self.move(gpos - self._drag_offset)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if not self._drag_moved:
                self._controller.on_click()
                self._sync_after_transition()
            self._drag_offset = None
            self._last_drag_pos = None

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._controller.on_double_click()
            self._sync_after_transition()

    def _open_menu(self, pos: QPoint) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(build_menu_stylesheet(load_ide_theme()))

        char_menu = menu.addMenu("Character")
        char_group = QActionGroup(char_menu)
        char_group.setExclusive(True)
        for pet_id, pack in self._packs.items():
            act = QAction(pack.manifest.display_name, char_menu, checkable=True)
            act.setChecked(self._pet_id == pet_id)
            act.triggered.connect(lambda _checked=False, pid=pet_id: self.select_pet(pid))
            char_group.addAction(act)
            char_menu.addAction(act)

        menu.addSeparator()
        state_group = QActionGroup(menu)
        state_group.setExclusive(True)
        for state, spec in ANIMATIONS.items():
            act = QAction(spec.label, menu, checkable=True)
            act.setChecked(self._controller.state == state)
            act.triggered.connect(lambda _checked=False, s=state: self._apply_state(s))
            state_group.addAction(act)
            menu.addAction(act)

        menu.addSeparator()
        auto_act = QAction("Autonomous Life", menu, checkable=True)
        auto_act.setChecked(self._controller.auto_life)
        auto_act.triggered.connect(lambda checked: setattr(self._controller, "auto_life", checked))
        menu.addAction(auto_act)

        top_act = QAction("Always on Top", menu, checkable=True)
        top_act.setChecked(self._always_on_top)
        top_act.triggered.connect(self._toggle_top)
        menu.addAction(top_act)

        quit_act = QAction("Quit", menu)
        quit_act.triggered.connect(QApplication.quit)
        menu.addAction(quit_act)
        menu.exec(pos)

    def _toggle_top(self, checked: bool) -> None:
        self._always_on_top = checked
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, checked)
        self.show()


def run_app(
    packs: dict[str, PetPack],
    initial_pet_id: str,
    *,
    auto_life: bool = True,
    hook_port: int = DEFAULT_BRIDGE_PORT,
    enable_bridge: bool = True,
) -> int:
    """Start the Qt application event loop for the selected pet pack."""
    if enable_bridge and is_deskpet_bridge_health(probe_bridge(hook_port)):
        return 0
    app = QApplication(sys.argv[:1])
    try:
        window = PetWindow(
            packs,
            initial_pet_id,
            auto_life=auto_life,
            hook_port=hook_port,
            enable_bridge=enable_bridge,
        )
    except BridgeAlreadyRunningError:
        return 0
    app.aboutToQuit.connect(window.stop_bridge)
    window.show()
    try:
        return app.exec()
    finally:
        window.stop_bridge()
