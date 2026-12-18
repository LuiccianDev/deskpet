"""Headless Qt tests for on-demand clipped row decoding in PetWindow."""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from deskpet.models import (
    ANIMATIONS,
    ATLAS_HEIGHT,
    ATLAS_WIDTH,
    CELL_HEIGHT,
    CELL_WIDTH,
    AnimationVariant,
    PetManifest,
    PetPack,
    PetState,
)
from deskpet.registry import discover_pets

try:
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QImage, QPixmap, QPixmapCache
    from PySide6.QtWidgets import QApplication

    from deskpet.ui import DEFAULT_ROW_CACHE_SIZE, PetWindow, _row_clip_rect
except ImportError as exc:
    pytest.skip(f"PySide6 GUI runtime unavailable: {exc}", allow_module_level=True)

SHIPPED_PETS_DIR = Path(__file__).resolve().parent.parent / "pets"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(["deskpet-test"])
    assert isinstance(app, QApplication)
    return app


@pytest.fixture(scope="module")
def shipped_packs() -> dict[str, PetPack]:
    return discover_pets(SHIPPED_PETS_DIR)


def test_startup_decodes_only_active_state_row(
    qapp: QApplication, shipped_packs: dict[str, PetPack]
):
    window = PetWindow(shipped_packs, "femme_soule", auto_life=False, enable_bridge=False)
    try:
        assert list(window._row_cache.keys()) == [PetState.IDLE]
        assert window._variant_sheets == {}

        idle_pix = window._row_cache[PetState.IDLE]
        expected_w = len(ANIMATIONS[PetState.IDLE].frame_times_ms) * CELL_WIDTH
        assert (idle_pix.width(), idle_pix.height()) == (expected_w, CELL_HEIGHT)
        assert idle_pix.width() < ATLAS_WIDTH
        assert idle_pix.height() < ATLAS_HEIGHT
    finally:
        window.close()


def test_clipped_row_dimensions_and_pixels_match_full_atlas(
    qapp: QApplication, shipped_packs: dict[str, PetPack]
):
    pack = shipped_packs["amber"]
    full_atlas = QImage(str(pack.spritesheet_file))
    assert not full_atlas.isNull()

    window = PetWindow(shipped_packs, "amber", auto_life=False, enable_bridge=False)
    try:
        for state, spec in ANIMATIONS.items():
            rect = _row_clip_rect(state)
            expected_w = len(spec.frame_times_ms) * CELL_WIDTH
            assert rect == QRect(0, spec.row * CELL_HEIGHT, expected_w, CELL_HEIGHT)

            row_pix = window._get_row_pixmap(state)
            assert row_pix is not None
            assert (row_pix.width(), row_pix.height()) == (expected_w, CELL_HEIGHT)
            expected_img = full_atlas.copy(rect).convertToFormat(row_pix.toImage().format())
            assert row_pix.toImage() == expected_img
            assert len(window._row_cache) <= DEFAULT_ROW_CACHE_SIZE
    finally:
        window.close()


def test_row_cache_enforces_lru_eviction_bound(
    qapp: QApplication, shipped_packs: dict[str, PetPack]
):
    window = PetWindow(
        shipped_packs,
        "femme_soule",
        auto_life=False,
        enable_bridge=False,
        row_cache_size=2,
    )
    try:
        assert list(window._row_cache.keys()) == [PetState.IDLE]

        window._apply_state(PetState.CODING)
        window.grab()
        assert list(window._row_cache.keys()) == [PetState.IDLE, PetState.CODING]

        # Touch IDLE so CODING becomes the least-recently-used entry.
        window._apply_state(PetState.IDLE)
        window.grab()
        assert list(window._row_cache.keys()) == [PetState.CODING, PetState.IDLE]

        # Loading REVIEW must evict CODING, keeping IDLE and REVIEW.
        window._apply_state(PetState.REVIEW)
        window.grab()
        assert list(window._row_cache.keys()) == [PetState.IDLE, PetState.REVIEW]

        resident_bytes = sum(p.width() * p.height() * 4 for p in window._row_cache.values())
        assert resident_bytes <= 2 * 8 * CELL_WIDTH * CELL_HEIGHT * 4
    finally:
        window.close()


def test_select_pet_clears_caches_and_qpixmapcache_before_decoding(
    qapp: QApplication,
    shipped_packs: dict[str, PetPack],
    monkeypatch: pytest.MonkeyPatch,
):
    window = PetWindow(shipped_packs, "amber", auto_life=False, enable_bridge=False)
    try:
        # Populate both row cache and variant cache before switching pets.
        window._controller.apply_external_event(
            PetState.CODING, "Running...", agent_busy=True, trigger="PreToolUse:bash"
        )
        window.grab()
        assert window._row_cache
        assert window._variant_sheets

        cache_cleared = False
        orig_clear = QPixmapCache.clear

        def spy_clear() -> None:
            nonlocal cache_cleared
            cache_cleared = True
            orig_clear()

        observed_before_decode: list[tuple[int, int, bool]] = []
        orig_decode = window._decode_row_pixmap

        def spy_decode(state: PetState) -> QPixmap | None:
            observed_before_decode.append(
                (len(window._row_cache), len(window._variant_sheets), cache_cleared)
            )
            return orig_decode(state)

        monkeypatch.setattr(QPixmapCache, "clear", spy_clear)
        monkeypatch.setattr(window, "_decode_row_pixmap", spy_decode)

        window.select_pet("ryu-chan", persist=False)

        assert observed_before_decode == [(0, 0, True)]
        assert list(window._row_cache.keys()) == [window._controller.state]
        assert window._variant_sheets == {}
    finally:
        window.close()


def test_variant_precedence_and_corrupt_variant_fallback(
    qapp: QApplication,
    shipped_packs: dict[str, PetPack],
    tmp_path: Path,
):
    # 1. Shipped pack with valid variant loads lazily and renders variant pixels.
    window = PetWindow(shipped_packs, "amber", auto_life=False, enable_bridge=False)
    try:
        assert window._variant_sheets == {}
        window._controller.apply_external_event(
            PetState.CODING, "Running...", agent_busy=True, trigger="PreToolUse:bash"
        )
        assert window._controller.active_variant == "v2"
        rendered = window.grab()
        assert not rendered.isNull()
        assert ("coding", "v2") in window._variant_sheets
        # Base CODING row did not need to be decoded because variant took precedence.
        assert PetState.CODING not in window._row_cache
    finally:
        window.close()

    # 2. Corrupt variant file falls back cleanly to the base clipped row.
    amber = shipped_packs["amber"]
    bad_variant = tmp_path / "broken_v2.webp"
    bad_variant.write_bytes(b"not-a-valid-webp")
    sheet_copy = tmp_path / "spritesheet.webp"
    sheet_copy.write_bytes(amber.spritesheet_file.read_bytes())

    manifest = PetManifest(
        id="fallback-pet",
        display_name="Fallback Pet",
        description="Test fallback",
        sprite_version_number=2,
        spritesheet_path="spritesheet.webp",
        variants={
            "coding": (
                AnimationVariant(
                    id="v2",
                    path="broken_v2.webp",
                    frames=6,
                    triggers=("PreToolUse:bash",),
                ),
            )
        },
    )
    pack = PetPack(manifest=manifest, root_dir=tmp_path, spritesheet_file=sheet_copy)
    fallback_window = PetWindow(
        {"fallback-pet": pack}, "fallback-pet", auto_life=False, enable_bridge=False
    )
    try:
        fallback_window._controller.apply_external_event(
            PetState.CODING, "Running...", agent_busy=True, trigger="PreToolUse:bash"
        )
        assert fallback_window._controller.active_variant == "v2"
        rendered = fallback_window.grab()
        assert not rendered.isNull()
        assert ("coding", "v2") in fallback_window._failed_variants
        assert PetState.CODING in fallback_window._row_cache
    finally:
        fallback_window.close()


def test_corrupt_spritesheet_fails_safely_without_crashing(
    qapp: QApplication,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    bad_sheet = tmp_path / "spritesheet.webp"
    bad_sheet.write_bytes(b"corrupt-image-bytes")
    manifest = PetManifest(
        id="broken-pet",
        display_name="Broken Pet",
        description="Broken spritesheet test",
        sprite_version_number=2,
        spritesheet_path="spritesheet.webp",
    )
    pack = PetPack(manifest=manifest, root_dir=tmp_path, spritesheet_file=bad_sheet)

    window = PetWindow({"broken-pet": pack}, "broken-pet", auto_life=False, enable_bridge=False)
    try:
        assert window._row_cache == {}
        assert PetState.IDLE in window._failed_rows
        err_first = capsys.readouterr().err
        assert "failed to load spritesheet row 'idle'" in err_first

        # Painting repeatedly must not crash or re-log warnings on every frame.
        rendered = window.grab()
        assert not rendered.isNull()
        assert capsys.readouterr().err == ""
    finally:
        window.close()


def test_sequential_switching_across_all_shipped_pets(
    qapp: QApplication, shipped_packs: dict[str, PetPack]
):
    expected_ids = ["amber", "aqua-maid", "femme_soule", "kitsune", "ryu-chan"]
    window = PetWindow(shipped_packs, expected_ids[0], auto_life=False, enable_bridge=False)
    try:
        for pet_id in expected_ids:
            window.select_pet(pet_id, persist=False)
            rendered = window.grab()
            assert not rendered.isNull()
            assert list(window._row_cache.keys()) == [PetState.IDLE]
            assert window._variant_sheets == {}
    finally:
        window.close()
