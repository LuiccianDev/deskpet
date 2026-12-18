"""Offscreen Qt tests for lazy variant strip decoding and caching in PetWindow."""

from __future__ import annotations

import importlib
import os
from pathlib import Path

import pytest
from PIL import Image

from deskpet.hooks import StateSnapshot
from deskpet.models import (
    ATLAS_HEIGHT,
    ATLAS_WIDTH,
    CELL_HEIGHT,
    CELL_WIDTH,
    AnimationVariant,
    PetManifest,
    PetPack,
    PetState,
)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    QPixmap = importlib.import_module("PySide6.QtGui").QPixmap
    QApplication = importlib.import_module("PySide6.QtWidgets").QApplication
    ui_mod = importlib.import_module("deskpet.ui")
except (ImportError, OSError) as exc:
    pytest.skip(f"PySide6 GUI runtime unavailable: {exc}", allow_module_level=True)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def _write_solid_webp(path: Path, size: tuple[int, int], rgba: tuple[int, int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", size, rgba).save(path, format="WEBP", lossless=True)


def _make_pack(
    root: Path,
    pet_id: str,
    *,
    base_rgba: tuple[int, int, int, int] = (20, 60, 200, 255),
    variants: dict[str, list[tuple[str, str, int, tuple[str, ...], tuple[int, int, int, int]]]]
    | None = None,
) -> PetPack:
    pack_dir = root / pet_id
    sheet_path = pack_dir / "spritesheet.webp"
    _write_solid_webp(sheet_path, (ATLAS_WIDTH, ATLAS_HEIGHT), base_rgba)

    manifest_variants: dict[str, tuple[AnimationVariant, ...]] = {}
    for state_key, specs in (variants or {}).items():
        entries: list[AnimationVariant] = []
        for vid, rel_path, frames, triggers, rgba in specs:
            target = pack_dir / rel_path
            if target.resolve().is_relative_to(pack_dir.resolve()):
                _write_solid_webp(target, (CELL_WIDTH * frames, CELL_HEIGHT), rgba)
            entries.append(
                AnimationVariant(id=vid, path=rel_path, frames=frames, triggers=triggers)
            )
        manifest_variants[state_key] = tuple(entries)

    manifest = PetManifest(
        id=pet_id,
        display_name=pet_id.title(),
        description="Test pet",
        sprite_version_number=2,
        spritesheet_path="spritesheet.webp",
        variants=manifest_variants,
    )
    return PetPack(manifest=manifest, root_dir=pack_dir, spritesheet_file=sheet_path)


def _sample_sprite_rgb(window: ui_mod.PetWindow) -> tuple[int, int, int]:
    rendered = window.grab().toImage()
    px = rendered.pixelColor(window.width() // 2, window.height() - CELL_HEIGHT // 2 - 6)
    return (px.red(), px.green(), px.blue())


def _track_pixmap_loads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    decoded: list[str] = []
    real_qpixmap = QPixmap

    def _recording_qpixmap(*args, **kwargs):
        if args and isinstance(args[0], str) and args[0]:
            decoded.append(args[0])
        return real_qpixmap(*args, **kwargs)

    monkeypatch.setattr(ui_mod, "QPixmap", _recording_qpixmap)
    return decoded


def test_select_pet_decodes_zero_variants_and_validates_paths(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "escape.webp"
    _write_solid_webp(outside, (CELL_WIDTH * 2, CELL_HEIGHT), (255, 0, 0, 255))

    pack = _make_pack(
        tmp_path,
        "alpha",
        variants={
            "coding": [
                ("v2", "variants/coding_v2.webp", 2, ("PreToolUse:bash",), (0, 200, 60, 255)),
                ("v3", "variants/coding_v3.webp", 2, ("PreToolUse:edit",), (200, 200, 0, 255)),
                ("escape", "../escape.webp", 2, ("PreToolUse:escape",), (255, 0, 0, 255)),
            ],
            "review": [
                ("v2", "variants/review_v2.webp", 2, ("PostToolUse",), (180, 40, 220, 255)),
            ],
        },
    )
    decoded = _track_pixmap_loads(monkeypatch)

    window = ui_mod.PetWindow({"alpha": pack}, "alpha", auto_life=False, enable_bridge=False)
    try:
        assert decoded == [str(pack.spritesheet_file)]
        assert set(window._variant_paths.keys()) == {
            ("coding", "v2"),
            ("coding", "v3"),
            ("review", "v2"),
        }
        assert ("coding", "escape") not in window._variant_paths
        assert window._active_variant_key is None
        assert window._active_variant_pixmap is None
    finally:
        window.close()


def test_lazy_decode_single_variant_caches_and_evicts_on_transitions(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_rgb = (20, 60, 200)
    v2_rgb = (0, 200, 60)
    v3_rgb = (210, 170, 20)

    pack = _make_pack(
        tmp_path,
        "alpha",
        base_rgba=(*base_rgb, 255),
        variants={
            "coding": [
                ("v2", "variants/coding_v2.webp", 2, ("PreToolUse:bash",), (*v2_rgb, 255)),
                ("v3", "variants/coding_v3.webp", 2, ("PreToolUse:edit",), (*v3_rgb, 255)),
            ],
        },
    )
    decoded = _track_pixmap_loads(monkeypatch)

    window = ui_mod.PetWindow({"alpha": pack}, "alpha", auto_life=False, enable_bridge=False)
    try:
        decoded.clear()

        # Activate coding/v2 and paint twice: should decode only once and render v2 pixels.
        window._handle_bridge_event(PetState.CODING, "Running...", True, trigger="PreToolUse:bash")
        assert decoded == []
        assert _sample_sprite_rgb(window) == v2_rgb
        assert decoded == [str((pack.root_dir / "variants/coding_v2.webp").resolve())]
        assert window._active_variant_key == ("coding", "v2")
        assert window._active_variant_pixmap is not None
        first_pix = window._active_variant_pixmap

        # Second paint of the same variant hits the cache without re-decoding.
        assert _sample_sprite_rgb(window) == v2_rgb
        assert len(decoded) == 1
        assert window._active_variant_pixmap is first_pix

        # Switching to coding/v3 evicts v2 and decodes only v3.
        window._handle_bridge_event(PetState.CODING, "Editing...", True, trigger="PreToolUse:edit")
        assert _sample_sprite_rgb(window) == v3_rgb
        assert decoded[-1] == str((pack.root_dir / "variants/coding_v3.webp").resolve())
        assert len(decoded) == 2
        assert window._active_variant_key == ("coding", "v3")
        assert window._active_variant_pixmap is not first_pix

        # Switching to a non-variant state releases the cached variant pixmap on paint.
        window._apply_state(PetState.IDLE, "")
        assert _sample_sprite_rgb(window) == base_rgb
        assert window._active_variant_key is None
        assert window._active_variant_pixmap is None
        assert len(decoded) == 2
    finally:
        window.close()


def test_select_pet_releases_cached_variant_pixmap(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_a = _make_pack(
        tmp_path,
        "alpha",
        variants={
            "coding": [
                ("v2", "variants/coding_v2.webp", 2, ("PreToolUse:bash",), (0, 200, 60, 255)),
            ],
        },
    )
    pack_b = _make_pack(
        tmp_path,
        "beta",
        variants={
            "review": [
                ("v2", "variants/review_v2.webp", 2, ("PostToolUse",), (180, 40, 220, 255)),
            ],
        },
    )
    decoded = _track_pixmap_loads(monkeypatch)

    window = ui_mod.PetWindow(
        {"alpha": pack_a, "beta": pack_b}, "alpha", auto_life=False, enable_bridge=False
    )
    try:
        window._handle_bridge_event(PetState.CODING, "Running...", True, trigger="PreToolUse:bash")
        window.grab()
        assert window._active_variant_key == ("coding", "v2")
        assert window._active_variant_pixmap is not None

        decoded.clear()
        window.select_pet("beta", persist=False)

        assert window._active_variant_key is None
        assert window._active_variant_pixmap is None
        assert decoded == [str(pack_b.spritesheet_file)]
        assert set(window._variant_paths.keys()) == {("review", "v2")}
    finally:
        window.close()


@pytest.mark.parametrize("failure_mode", ["deleted", "corrupt"])
def test_missing_or_corrupt_variant_falls_back_to_base_without_retrying(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    base_rgb = (20, 60, 200)
    pack = _make_pack(
        tmp_path,
        "alpha",
        base_rgba=(*base_rgb, 255),
        variants={
            "coding": [
                ("v2", "variants/coding_v2.webp", 2, ("PreToolUse:bash",), (0, 200, 60, 255)),
            ],
        },
    )
    decoded = _track_pixmap_loads(monkeypatch)

    window = ui_mod.PetWindow({"alpha": pack}, "alpha", auto_life=False, enable_bridge=False)
    try:
        vpath = pack.root_dir / "variants/coding_v2.webp"
        assert ("coding", "v2") in window._variant_paths
        if failure_mode == "deleted":
            vpath.unlink()
        else:
            vpath.write_bytes(b"not-a-valid-webp")

        decoded.clear()
        window._handle_bridge_event(PetState.CODING, "Running...", True, trigger="PreToolUse:bash")

        # First paint drops the broken key and falls back to the base atlas.
        assert _sample_sprite_rgb(window) == base_rgb
        assert ("coding", "v2") not in window._variant_paths
        assert window._active_variant_key is None
        assert window._active_variant_pixmap is None
        first_decode_count = len(decoded)
        assert first_decode_count == (0 if failure_mode == "deleted" else 1)

        # Subsequent paints do not retry decoding the dropped variant.
        assert _sample_sprite_rgb(window) == base_rgb
        assert len(decoded) == first_decode_count
    finally:
        window.close()


def test_startup_snapshot_variant_decodes_lazily_on_first_paint(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v2_rgb = (0, 200, 60)
    pack = _make_pack(
        tmp_path,
        "alpha",
        variants={
            "coding": [
                ("v2", "variants/coding_v2.webp", 2, ("PreToolUse:bash",), (*v2_rgb, 255)),
            ],
        },
    )
    snapshot = StateSnapshot(
        state=PetState.CODING,
        message="Restored",
        agent_busy=True,
        pet_id="alpha",
        source="hook",
        updated_at="2026-01-01T00:00:00+00:00",
        trigger="PreToolUse:bash",
    )
    monkeypatch.setattr(ui_mod, "load_state_snapshot", lambda _path: snapshot)

    class _DummyBridge:
        def __init__(self, _callbacks, port: int = 0) -> None:
            self.port = port

        def start(self) -> bool:
            return False

        def stop(self) -> None:
            pass

    monkeypatch.setattr(ui_mod, "BridgeServer", _DummyBridge)
    decoded = _track_pixmap_loads(monkeypatch)

    window = ui_mod.PetWindow({"alpha": pack}, "alpha", auto_life=False, enable_bridge=True)
    try:
        # Constructor applied the snapshot variant, but has not decoded it yet.
        assert window._controller.state == PetState.CODING
        assert window._controller.active_variant == "v2"
        assert decoded == [str(pack.spritesheet_file)]
        assert window._active_variant_key is None
        assert window._active_variant_pixmap is None

        # First paint decodes and renders the active variant strip.
        assert _sample_sprite_rgb(window) == v2_rgb
        assert decoded == [
            str(pack.spritesheet_file),
            str((pack.root_dir / "variants/coding_v2.webp").resolve()),
        ]
        assert window._active_variant_key == ("coding", "v2")
        assert window._active_variant_pixmap is not None
    finally:
        window.close()
