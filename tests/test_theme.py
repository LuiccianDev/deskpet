import json
import os
import time
from pathlib import Path

import pytest

from deskpet import theme as theme_mod
from deskpet.theme import (
    DEFAULT_THEME,
    MAX_THEME_FILE_BYTES,
    IdeTheme,
    blend_hex,
    bubble_colors,
    build_menu_stylesheet,
    clear_theme_cache,
    load_ide_theme,
)


def test_load_ide_theme_parses_antigravity_preset_and_surface_bg(tmp_path: Path):
    clear_theme_cache()
    storage = tmp_path / "app_storage.json"
    storage.write_text(
        json.dumps({"theme-preset-dark": "Dracula", "hubSurfaceBackgroundColor": "#282A36"}),
        encoding="utf-8",
    )
    theme = load_ide_theme(storage)
    assert theme.preset == "Dracula"
    assert theme.background == "#282a36"
    assert theme.foreground == "#f8f8f2"
    assert theme.accent == "#bd93f9"


def test_load_ide_theme_falls_back_on_missing_or_corrupt_file(tmp_path: Path):
    clear_theme_cache()
    assert load_ide_theme(tmp_path / "missing.json") == DEFAULT_THEME
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not-json", encoding="utf-8")
    assert load_ide_theme(corrupt) == DEFAULT_THEME
    non_dict = tmp_path / "list.json"
    non_dict.write_text("[]", encoding="utf-8")
    assert load_ide_theme(non_dict) == DEFAULT_THEME


def test_load_ide_theme_invalidates_cache_on_file_update(tmp_path: Path):
    clear_theme_cache()
    storage = tmp_path / "app_storage.json"
    storage.write_text(json.dumps({"theme-preset-dark": "Dracula"}), encoding="utf-8")
    assert load_ide_theme(storage).preset == "Dracula"

    storage.write_text(
        json.dumps({"theme-preset-dark": "Nord", "hubSurfaceBackgroundColor": "#2E3440"}),
        encoding="utf-8",
    )
    updated = load_ide_theme(storage)
    assert updated.preset == "Nord"
    assert updated.background == "#2e3440"
    assert updated.accent == "#88c0d0"


def test_load_ide_theme_sanitizes_hex_and_guards_light_contrast(tmp_path: Path):
    clear_theme_cache()
    storage = tmp_path / "app_storage.json"
    storage.write_text(
        json.dumps(
            {
                "theme-preset-dark": "UnknownPreset",
                "hubSurfaceBackgroundColor": "#fff",
                "theme-accent": "javascript:alert(1)",
            }
        ),
        encoding="utf-8",
    )
    theme = load_ide_theme(storage)
    assert theme.background == "#ffffff"
    assert theme.foreground == "#1f2328"
    assert theme.accent == DEFAULT_THEME.accent


def test_build_menu_stylesheet_and_bubble_colors_use_validated_theme():
    theme = IdeTheme(background="#282a36", foreground="#f8f8f2", accent="#bd93f9", preset="Dracula")
    css = build_menu_stylesheet(theme)
    assert "#282a36" in css
    assert "#f8f8f2" in css
    assert blend_hex("#282a36", "#bd93f9", 0.22) in css
    assert "border-radius: 4px" in css

    bg, border, fg = bubble_colors(theme)
    assert bg == "#282a36"
    assert fg == "#f8f8f2"
    assert border.startswith("#") and len(border) == 7


def test_load_ide_theme_rejects_symlink_fifo_and_oversized(tmp_path: Path):
    clear_theme_cache()
    real_storage = tmp_path / "real_storage.json"
    real_storage.write_text(json.dumps({"theme-preset-dark": "Dracula"}), encoding="utf-8")

    sym_storage = tmp_path / "sym_storage.json"
    try:
        os.symlink(real_storage, sym_storage)
    except OSError:
        sym_storage = None
    if sym_storage is not None:
        assert load_ide_theme(sym_storage) == DEFAULT_THEME

    oversized = tmp_path / "oversized.json"
    oversized.write_text(
        '{"theme-preset-dark":"Dracula","pad":"' + ("x" * (MAX_THEME_FILE_BYTES + 128)) + '"}',
        encoding="utf-8",
    )
    assert load_ide_theme(oversized) == DEFAULT_THEME

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "theme.fifo"
        os.mkfifo(fifo)
        start = time.monotonic()
        assert load_ide_theme(fifo) == DEFAULT_THEME
        assert time.monotonic() - start < 1.0


def test_load_ide_theme_uses_lstat_cache_without_rereading_unchanged_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    clear_theme_cache()
    storage = tmp_path / "app_storage.json"
    storage.write_text(json.dumps({"theme-preset-dark": "Dracula"}), encoding="utf-8")

    calls = 0
    real_reader = theme_mod.read_regular_file_text

    def counting_reader(path: Path, *, max_bytes: int, encoding: str = "utf-8"):
        nonlocal calls
        calls += 1
        return real_reader(path, max_bytes=max_bytes, encoding=encoding)

    monkeypatch.setattr(theme_mod, "read_regular_file_text", counting_reader)

    assert load_ide_theme(storage).preset == "Dracula"
    assert load_ide_theme(storage).preset == "Dracula"
    assert calls == 1

    storage.write_text(
        json.dumps({"theme-preset-dark": "Nord", "hubSurfaceBackgroundColor": "#2E3440"}),
        encoding="utf-8",
    )
    assert load_ide_theme(storage).preset == "Nord"
    assert calls == 2
