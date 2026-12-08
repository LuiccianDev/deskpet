"""Spritesheet slicing, outer-background removal, and animated WebP export."""

from __future__ import annotations

from collections import deque
from pathlib import Path

import numpy as np
from PIL import Image, ImageEnhance

from deskpet.models import (
    ANIMATIONS,
    ATLAS_HEIGHT,
    ATLAS_WIDTH,
    CELL_HEIGHT,
    CELL_WIDTH,
    GRID_COLS,
    GRID_ROWS,
    PetState,
)

ANIMATION_FILENAMES: dict[PetState, str] = {
    PetState.IDLE: "idle",
    PetState.RUNNING_RIGHT: "walk_right",
    PetState.RUNNING_LEFT: "walk_left",
    PetState.WAVING: "waving",
    PetState.JUMPING: "jumping",
    PetState.FAILED: "failed",
    PetState.WAITING: "waiting",
    PetState.CODING: "running",
    PetState.REVIEW: "review",
}


def remove_outer_bg(cell: Image.Image, bg_rgb: np.ndarray, tolerance: int) -> Image.Image:
    """Remove only exterior background connected to cell edges, softening 1px JPEG halo."""
    rgba = np.array(cell.convert("RGBA"))
    h, w, _ = rgba.shape
    rgb = rgba[:, :, :3].astype(np.int16)
    dist = np.max(np.abs(rgb - bg_rgb.astype(np.int16)), axis=2)
    is_bg = dist <= tolerance

    visited = np.zeros((h, w), dtype=bool)
    queue: deque[tuple[int, int]] = deque()

    for x in range(w):
        for y in (0, h - 1):
            if is_bg[y, x] and not visited[y, x]:
                visited[y, x] = True
                queue.append((y, x))
    for y in range(h):
        for x in (0, w - 1):
            if is_bg[y, x] and not visited[y, x]:
                visited[y, x] = True
                queue.append((y, x))

    while queue:
        cy, cx = queue.popleft()
        rgba[cy, cx, 3] = 0
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < h and 0 <= nx < w and not visited[ny, nx] and is_bg[ny, nx]:
                visited[ny, nx] = True
                queue.append((ny, nx))

    alpha = rgba[:, :, 3]
    transparent = alpha == 0
    padded = np.pad(transparent, 1, mode="constant", constant_values=False)
    border_opaque = (~transparent) & (
        padded[:-2, 1:-1] | padded[2:, 1:-1] | padded[1:-1, :-2] | padded[1:-1, 2:]
    )
    halo_dist = dist[border_opaque]
    soft_mask = halo_dist <= (tolerance + 20)
    if np.any(soft_mask):
        ys, xs = np.where(border_opaque)
        for y, x, d in zip(ys[soft_mask], xs[soft_mask], halo_dist[soft_mask], strict=True):
            factor = max(0.0, min(1.0, (int(d) - tolerance) / 20.0))
            rgba[y, x, 3] = int(rgba[y, x, 3] * factor)

    return Image.fromarray(rgba, mode="RGBA")


def detect_bg_color(img: Image.Image, mode: str) -> np.ndarray | None:
    """Resolve background RGB color from explicit mode or top-left pixel sample."""
    if mode == "none":
        return None
    if mode == "black":
        return np.array([0, 0, 0], dtype=np.uint8)
    if mode == "white":
        return np.array([255, 255, 255], dtype=np.uint8)
    if mode == "auto":
        return np.array(img.convert("RGB"))[0, 0]
    raise ValueError(f"Unsupported bg_mode: {mode!r}")


def convert_sheet(
    input_path: Path,
    out_dir: Path,
    *,
    bg_mode: str = "auto",
    tolerance: int = 28,
    no_upscale: bool = False,
) -> list[Path]:
    """Slice an 8x11 spritesheet into a 1536x2288 RGBA atlas and 9 animated WebP files."""
    with Image.open(input_path) as source:
        img = source.convert("RGBA")

    bg_rgb = detect_bg_color(img, bg_mode)
    out_dir.mkdir(parents=True, exist_ok=True)

    native_w = max(1, round(img.width / GRID_COLS))
    native_h = max(1, round(img.height / GRID_ROWS))
    is_small_source = native_w < CELL_WIDTH or native_h < CELL_HEIGHT

    atlas = Image.new("RGBA", (ATLAS_WIDTH, ATLAS_HEIGHT), (0, 0, 0, 0))
    native_cells: dict[tuple[int, int], Image.Image] = {}

    for row in range(GRID_ROWS):
        for col in range(GRID_COLS):
            x1 = round(col * img.width / GRID_COLS)
            x2 = round((col + 1) * img.width / GRID_COLS)
            y1 = round(row * img.height / GRID_ROWS)
            y2 = round((row + 1) * img.height / GRID_ROWS)
            cell = img.crop((x1, y1, x2, y2))
            if bg_rgb is not None:
                cell = remove_outer_bg(cell, bg_rgb, tolerance)

            if no_upscale:
                native_cells[(row, col)] = cell.resize(
                    (native_w, native_h), Image.Resampling.LANCZOS
                )

            resized = cell.resize((CELL_WIDTH, CELL_HEIGHT), Image.Resampling.LANCZOS)
            if is_small_source:
                resized = ImageEnhance.Sharpness(resized).enhance(1.25)
            atlas.paste(resized, (col * CELL_WIDTH, row * CELL_HEIGHT))

    written: list[Path] = []
    atlas_path = out_dir / "spritesheet.webp"
    atlas.save(atlas_path, format="WEBP", lossless=True)
    written.append(atlas_path)

    for state, spec in ANIMATIONS.items():
        if no_upscale:
            frames = [native_cells[(spec.row, col)] for col in range(len(spec.frame_times_ms))]
        else:
            frames = [
                atlas.crop(
                    (
                        col * CELL_WIDTH,
                        spec.row * CELL_HEIGHT,
                        (col + 1) * CELL_WIDTH,
                        (spec.row + 1) * CELL_HEIGHT,
                    )
                )
                for col in range(len(spec.frame_times_ms))
            ]
        anim_path = out_dir / f"{ANIMATION_FILENAMES[state]}.webp"
        frames[0].save(
            anim_path,
            format="WEBP",
            save_all=True,
            append_images=frames[1:],
            duration=list(spec.frame_times_ms),
            loop=0,
            disposal=2,
            lossless=True,
        )
        written.append(anim_path)

    return written
