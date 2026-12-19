"""Read-only Antigravity Appearance theme resolver with mtime caching."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from deskpet.fs_safety import read_regular_file_text

_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
MAX_THEME_FILE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class IdeTheme:
    """Resolved IDE theme palette exposed to the sidecar and Qt UI."""

    background: str
    foreground: str
    accent: str
    preset: str = "Default"

    def to_dict(self) -> dict[str, str]:
        return {
            "background": self.background,
            "foreground": self.foreground,
            "accent": self.accent,
            "preset": self.preset,
        }


DEFAULT_THEME = IdeTheme(
    background="#18191c",
    foreground="#e4e6eb",
    accent="#4da8da",
    preset="Default",
)

PRESET_THEMES: dict[str, tuple[str, str, str]] = {
    "default": ("#18191c", "#e4e6eb", "#4da8da"),
    "default dark+": ("#1e1e1e", "#d4d4d4", "#007acc"),
    "dark": ("#18191c", "#e4e6eb", "#4da8da"),
    "light": ("#f8f9fb", "#1f2328", "#0969da"),
    "dracula": ("#282a36", "#f8f8f2", "#bd93f9"),
    "nord": ("#2e3440", "#eceff4", "#88c0d0"),
    "catppuccin": ("#1e1e2e", "#cdd6f4", "#cba6f7"),
    "catppuccin mocha": ("#1e1e2e", "#cdd6f4", "#cba6f7"),
    "catppuccin macchiato": ("#24273a", "#cad3f5", "#c6a0f6"),
    "catppuccin frappe": ("#303446", "#c6d0f5", "#ca9ee6"),
    "catppuccin latte": ("#eff1f5", "#4c4f69", "#8839ef"),
    "tokyo night": ("#1a1b26", "#c0caf5", "#7aa2f7"),
    "tokyo night storm": ("#24283b", "#c0caf5", "#7aa2f7"),
    "one dark": ("#282c34", "#abb2bf", "#61afef"),
    "one dark pro": ("#282c34", "#abb2bf", "#61afef"),
    "github dark": ("#0d1117", "#e6edf3", "#58a6ff"),
    "github light": ("#ffffff", "#1f2328", "#0969da"),
    "monokai": ("#272822", "#f8f8f2", "#a6e22e"),
    "monokai pro": ("#2d2a2e", "#fcfcfa", "#ffd866"),
    "gruvbox": ("#282828", "#ebdbb2", "#fabd2f"),
    "gruvbox dark": ("#282828", "#ebdbb2", "#fabd2f"),
    "solarized dark": ("#002b36", "#93a1a1", "#268bd2"),
    "solarized light": ("#fdf6e3", "#586e75", "#268bd2"),
    "rose pine": ("#191724", "#e0def4", "#ebbcba"),
    "ayu dark": ("#0b0e14", "#bfbdb6", "#e6b450"),
    "synthwave84": ("#262335", "#ffffff", "#ff7edb"),
}

_cache_lock = threading.Lock()
_cached_key: tuple[Path, int, int] | None = None
_cached_theme: IdeTheme = DEFAULT_THEME


def clear_theme_cache() -> None:
    """Reset cached Antigravity theme state (primarily for tests)."""
    global _cached_key, _cached_theme
    with _cache_lock:
        _cached_key = None
        _cached_theme = DEFAULT_THEME


def default_antigravity_storage_path() -> Path | None:
    """Return the platform path to Antigravity's app_storage.json."""
    override = os.environ.get("DESKPET_THEME_FILE", "").strip()
    if override:
        return Path(override)
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / "Antigravity" / "app_storage.json"
        return Path.home() / "AppData" / "Roaming" / "Antigravity" / "app_storage.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Antigravity" / "app_storage.json"
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_cfg) if xdg_cfg else Path.home() / ".config"
    return base / "Antigravity" / "app_storage.json"


def _normalize_hex(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not _HEX_RE.match(raw):
        return None
    if len(raw) == 4:
        return ("#" + "".join(ch * 2 for ch in raw[1:])).lower()
    return raw.lower()


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    clean = _normalize_hex(hex_color) or DEFAULT_THEME.background
    return int(clean[1:3], 16), int(clean[3:5], 16), int(clean[5:7], 16)


def _luminance(hex_color: str) -> float:
    r, g, b = _hex_to_rgb(hex_color)
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0


def blend_hex(hex_a: str, hex_b: str, weight_b: float) -> str:
    """Blend two #rrggbb colors with weight_b clamped to [0.0, 1.0]."""
    t = max(0.0, min(1.0, weight_b))
    ra, ga, ba = _hex_to_rgb(hex_a)
    rb, gb, bb = _hex_to_rgb(hex_b)
    r = round(ra * (1.0 - t) + rb * t)
    g = round(ga * (1.0 - t) + gb * t)
    b = round(ba * (1.0 - t) + bb * t)
    return f"#{r:02x}{g:02x}{b:02x}"


def _resolve_from_mapping(data: dict) -> IdeTheme:
    mode = str(data.get("theme-mode", "")).strip().lower()
    preset_key = "theme-preset-light" if mode == "light" else "theme-preset-dark"
    preset = "Default"
    for key in (preset_key, "theme-preset-dark", "theme-preset-light"):
        candidate = data.get(key)
        if isinstance(candidate, str) and candidate.strip():
            preset = candidate.strip()
            break

    base_bg, base_fg, base_accent = PRESET_THEMES.get(
        preset.lower(),
        (DEFAULT_THEME.background, DEFAULT_THEME.foreground, DEFAULT_THEME.accent),
    )

    custom_section = data.get("theme-custom-light" if mode == "light" else "theme-custom-dark")
    custom_dict = custom_section if isinstance(custom_section, dict) else {}

    explicit_bg = (
        _normalize_hex(custom_dict.get("background"))
        or _normalize_hex(data.get("theme-background"))
        or _normalize_hex(data.get("hubSurfaceBackgroundColor"))
    )
    explicit_fg = _normalize_hex(custom_dict.get("foreground")) or _normalize_hex(
        data.get("theme-foreground")
    )
    explicit_accent = _normalize_hex(custom_dict.get("accent")) or _normalize_hex(
        data.get("theme-accent")
    )

    bg = explicit_bg or base_bg
    fg = explicit_fg or base_fg
    accent = explicit_accent or base_accent

    # Guard readable ink when a surface override clashes with the preset polarity.
    if _luminance(bg) > 0.60 and explicit_fg is None and _luminance(fg) > 0.50:
        fg = "#1f2328"
    elif _luminance(bg) < 0.40 and explicit_fg is None and _luminance(fg) < 0.50:
        fg = "#e4e6eb"

    return IdeTheme(background=bg, foreground=fg, accent=accent, preset=preset)


def load_ide_theme(storage_path: Path | None = None) -> IdeTheme:
    """Read Antigravity's active theme from app_storage.json with mtime caching."""
    global _cached_key, _cached_theme
    path = storage_path if storage_path is not None else default_antigravity_storage_path()
    if path is None:
        return DEFAULT_THEME

    try:
        lst = path.lstat()
    except OSError:
        return DEFAULT_THEME

    if not stat.S_ISREG(lst.st_mode) or lst.st_size > MAX_THEME_FILE_BYTES:
        return DEFAULT_THEME

    key = (path, lst.st_mtime_ns, lst.st_size)
    with _cache_lock:
        if _cached_key == key:
            return _cached_theme

    try:
        raw_text, fst = read_regular_file_text(path, max_bytes=MAX_THEME_FILE_BYTES)
        raw = json.loads(raw_text)
    except (OSError, ValueError, RecursionError):
        return DEFAULT_THEME

    if not isinstance(raw, dict):
        return DEFAULT_THEME

    theme = _resolve_from_mapping(raw)
    verified_key = (path, fst.st_mtime_ns, fst.st_size)
    with _cache_lock:
        _cached_key = verified_key
        _cached_theme = theme
    return theme


def bubble_colors(theme: IdeTheme) -> tuple[str, str, str]:
    """Return (background, border, foreground) hex strings for the Qt bubble."""
    bg = _normalize_hex(theme.background) or DEFAULT_THEME.background
    fg = _normalize_hex(theme.foreground) or DEFAULT_THEME.foreground
    border = blend_hex(bg, fg, 0.22)
    return bg, border, fg


def build_menu_stylesheet(theme: IdeTheme) -> str:
    """Build a validated Qt stylesheet for QMenu matching the active IDE theme."""
    bg = _normalize_hex(theme.background) or DEFAULT_THEME.background
    fg = _normalize_hex(theme.foreground) or DEFAULT_THEME.foreground
    accent = _normalize_hex(theme.accent) or DEFAULT_THEME.accent
    border = blend_hex(bg, fg, 0.18)
    hover = blend_hex(bg, accent, 0.22)
    return (
        f"QMenu {{ background-color: {bg}; color: {fg}; "
        f"border: 1px solid {border}; border-radius: 4px; padding: 4px; }}"
        "QMenu::item { padding: 5px 18px 5px 12px; border-radius: 3px; }"
        f"QMenu::item:selected {{ background-color: {hover}; color: {fg}; }}"
        f"QMenu::separator {{ height: 1px; background: {border}; margin: 4px 6px; }}"
    )
