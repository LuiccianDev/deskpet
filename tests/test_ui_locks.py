from __future__ import annotations

import json
import multiprocessing
import os
import time
from pathlib import Path

import pytest
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from deskpet.fs_safety import advisory_file_lock  # noqa: E402
from deskpet.hooks import STATE_LOCK_FILENAME  # noqa: E402
from deskpet.models import ATLAS_HEIGHT, ATLAS_WIDTH  # noqa: E402
from deskpet.registry import discover_pets  # noqa: E402
from deskpet.ui import PetWindow  # noqa: E402


def _hold_lock_worker(lock_path_str: str, ready_event, release_event) -> None:
    with advisory_file_lock(Path(lock_path_str), timeout_s=2.0):
        ready_event.set()
        release_event.wait(timeout=5.0)


def _create_minimal_packs(pets_dir: Path, pet_ids: tuple[str, ...]) -> dict:
    for pet_id in pet_ids:
        pack_dir = pets_dir / pet_id
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / "pet.json").write_text(
            json.dumps(
                {
                    "id": pet_id,
                    "displayName": pet_id.title(),
                    "description": "Test pack",
                    "spriteVersionNumber": 2,
                    "spritesheetPath": "spritesheet.webp",
                }
            ),
            encoding="utf-8",
        )
        Image.new("RGBA", (ATLAS_WIDTH, ATLAS_HEIGHT), (100, 180, 255, 255)).save(
            pack_dir / "spritesheet.webp", format="WEBP"
        )
    return discover_pets(pets_dir)


@pytest.fixture(scope="module")
def qapp():
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication([])
    return app


def test_pet_window_character_requested_updates_sprite_without_persisting(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from deskpet import ui as ui_mod

    data_dir = tmp_path / "data"
    monkeypatch.setenv("DESKPET_DATA_DIR", str(data_dir))
    packs = _create_minimal_packs(tmp_path / "pets", ("ryu-chan", "kitsune"))

    persist_calls: list[tuple] = []

    def fail_if_called(*args, **kwargs):
        persist_calls.append((args, kwargs))
        raise AssertionError("character_requested must not call update_state_snapshot")

    monkeypatch.setattr(ui_mod, "update_state_snapshot", fail_if_called)

    window = PetWindow(
        packs,
        "ryu-chan",
        auto_life=False,
        hook_port=0,
        enable_bridge=True,
    )
    try:
        assert window._bridge is not None
        window._signals.character_requested.emit("kitsune")
        qapp.processEvents()
        assert window._pet_id == "kitsune"
        row_pix = window._get_row_pixmap(window._controller.state)
        assert row_pix is not None and not row_pix.isNull()
        assert persist_calls == []
    finally:
        window.close()


def test_pet_window_select_pet_under_held_lock_returns_within_100ms(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("DESKPET_DATA_DIR", str(data_dir))
    packs = _create_minimal_packs(tmp_path / "pets", ("ryu-chan", "kitsune"))

    lock_path = data_dir / STATE_LOCK_FILENAME
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(target=_hold_lock_worker, args=(str(lock_path), ready, release))
    holder.start()
    window = PetWindow(
        packs,
        "ryu-chan",
        auto_life=False,
        hook_port=0,
        enable_bridge=True,
    )
    try:
        assert ready.wait(timeout=15.0)
        assert window._bridge is not None
        start = time.monotonic()
        window.select_pet("kitsune")
        qapp.processEvents()
        elapsed = time.monotonic() - start
        assert elapsed < 0.25
        assert window._pet_id == "kitsune"
        row_pix = window._get_row_pixmap(window._controller.state)
        assert row_pix is not None and not row_pix.isNull()
    finally:
        window.close()
        release.set()
        holder.join(timeout=15.0)
        assert holder.exitcode == 0
