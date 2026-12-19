"""Spritesheet slicing, outer-background removal, and animated WebP export."""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import re
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import numpy as np
from PIL import Image, ImageEnhance

from deskpet.fs_safety import (
    atomic_write_bytes,
    atomic_write_text,
    ensure_private_dir,
    is_symlink_or_junction,
    read_regular_file_bytes,
    reject_symlink_ancestors,
)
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

ALLOWED_SOURCE_FORMATS: tuple[str, ...] = ("WEBP", "PNG", "JPEG")
MAX_SOURCE_IMAGE_BYTES = 50 * 1024 * 1024  # 50 MiB
MAX_SOURCE_IMAGE_PIXELS = 40_000_000


@contextlib.contextmanager
def _bounded_image_pixels() -> Iterator[None]:
    """Apply and restore Pillow's global MAX_IMAGE_PIXELS limit on the current thread."""
    previous_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = (
        MAX_SOURCE_IMAGE_PIXELS
        if previous_max is None
        else min(previous_max, MAX_SOURCE_IMAGE_PIXELS)
    )
    try:
        yield
    finally:
        Image.MAX_IMAGE_PIXELS = previous_max


@contextlib.contextmanager
def _open_source_image_unchecked_pixels(path: Path) -> Iterator[Image.Image]:
    """Open a source image with safe I/O, size, and format safeguards (caller guards pixels)."""
    try:
        raw_bytes, _st = read_regular_file_bytes(path, max_bytes=MAX_SOURCE_IMAGE_BYTES)
    except OSError as exc:
        if exc.errno == errno.EFBIG:
            raise ValueError(
                f"Source image {path} exceeds maximum allowed size ({MAX_SOURCE_IMAGE_BYTES} bytes)"
            ) from exc
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Source image must not be a symlink: {path}") from exc
        if exc.errno in (errno.EINVAL, errno.EISDIR) or (
            os.name == "nt" and exc.errno == errno.EACCES and path.is_dir()
        ):
            raise ValueError(f"Input spritesheet is not a regular file: {path}") from exc
        if exc.errno == errno.ENOENT:
            raise ValueError(f"Input spritesheet not found: {path}") from exc
        raise

    with Image.open(io.BytesIO(raw_bytes), formats=list(ALLOWED_SOURCE_FORMATS)) as img:
        yield img


@contextlib.contextmanager
def _open_source_image(path: Path) -> Iterator[Image.Image]:
    """Open a source spritesheet with explicit file size, pixel, and format safeguards."""
    with _bounded_image_pixels(), _open_source_image_unchecked_pixels(path) as img:
        yield img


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


def _flood_fill_exterior(is_bg: np.ndarray) -> np.ndarray:
    """Return 4-connected exterior mask of background pixels reachable from array borders."""
    mask = np.asarray(is_bg, dtype=bool)
    h, w = mask.shape
    if h == 0 or w == 0 or not mask.any():
        return np.zeros((h, w), dtype=bool)
    if mask.all():
        return np.ones((h, w), dtype=bool)

    reached = np.zeros((h, w), dtype=bool)
    reached[0, :] = mask[0, :]
    reached[-1, :] = mask[-1, :]
    reached[:, 0] = mask[:, 0]
    reached[:, -1] = mask[:, -1]
    if not reached.any() or h <= 2 or w <= 2:
        return reached

    h_starts = mask.copy()
    h_starts[:, 1:] &= ~mask[:, :-1]
    h_run_id = np.cumsum(h_starts.ravel(), dtype=np.int32).reshape(h, w)
    h_active = np.zeros(int(h_run_id[-1, -1]) + 1, dtype=bool)

    v_starts = mask.copy()
    v_starts[1:, :] &= ~mask[:-1, :]
    v_run_id = np.cumsum(v_starts.T.ravel(), dtype=np.int32).reshape(w, h).T
    v_active = np.zeros(int(v_run_id[-1, -1]) + 1, dtype=bool)

    prev_count = int(reached.sum())
    while True:
        h_active[h_run_id[reached]] = True
        reached = mask & h_active[h_run_id]

        v_active[v_run_id[reached]] = True
        reached = mask & v_active[v_run_id]

        count = int(reached.sum())
        if count == prev_count:
            break
        prev_count = count

    return reached


def remove_outer_bg(cell: Image.Image, bg_rgb: np.ndarray, tolerance: int) -> Image.Image:
    """Remove only exterior background connected to cell edges, softening 1px JPEG halo."""
    rgba = np.array(cell.convert("RGBA"))
    rgb = rgba[:, :, :3].astype(np.int16)
    dist = np.max(np.abs(rgb - bg_rgb.astype(np.int16)), axis=2)
    is_bg = dist <= tolerance

    exterior = _flood_fill_exterior(is_bg)
    rgba[exterior, 3] = 0

    alpha = rgba[:, :, 3]
    transparent = alpha == 0
    padded = np.pad(transparent, 1, mode="constant", constant_values=False)
    border_opaque = (~transparent) & (
        padded[:-2, 1:-1] | padded[2:, 1:-1] | padded[1:-1, :-2] | padded[1:-1, 2:]
    )
    soft_mask = border_opaque & (dist <= (tolerance + 20))
    if np.any(soft_mask):
        factors = np.clip((dist[soft_mask].astype(np.float64) - tolerance) / 20.0, 0.0, 1.0)
        rgba[soft_mask, 3] = (rgba[soft_mask, 3].astype(np.float64) * factors).astype(np.uint8)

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
        if img.mode in ("RGB", "RGBA"):
            pixel = img.getpixel((0, 0))
        else:
            pixel = img.crop((0, 0, 1, 1)).convert("RGB").getpixel((0, 0))
        return np.array(pixel[:3], dtype=np.uint8)
    raise ValueError(f"Unsupported bg_mode: {mode!r}")


def _validate_webp_method(webp_method: int) -> int:
    """Validate Pillow WebP compression method (integer 0..6)."""
    if (
        isinstance(webp_method, bool)
        or not isinstance(webp_method, int)
        or not 0 <= webp_method <= 6
    ):
        raise ValueError(f"Unsupported webp_method: {webp_method!r} (expected integer 0..6)")
    return webp_method


def _preflight_output_paths(
    out_dir: Path,
    planned_rel_paths: Iterable[Path],
    managed_subdirs: Iterable[Path] = (),
) -> None:
    """Reject symlinked/junctioned output ancestors, directories, or target files."""
    reject_symlink_ancestors(out_dir)
    if out_dir.exists() and not out_dir.is_dir():
        raise ValueError(f"Output path exists and is not a directory: {out_dir}")

    checked_dirs: set[Path] = set()

    def _check_subdir(path: Path) -> None:
        if path in checked_dirs:
            return
        checked_dirs.add(path)
        if is_symlink_or_junction(path):
            raise OSError(errno.ELOOP, "Refusing symlinked output directory", str(path))
        if path.exists() and not path.is_dir():
            raise NotADirectoryError(
                errno.ENOTDIR, "Output directory path is not a directory", str(path)
            )

    for subdir in managed_subdirs:
        current = out_dir
        for part in subdir.parts:
            current = current / part
            _check_subdir(current)

    for rel_path in planned_rel_paths:
        current = out_dir
        for part in rel_path.parts[:-1]:
            current = current / part
            _check_subdir(current)

        dst_file = out_dir / rel_path
        if is_symlink_or_junction(dst_file):
            raise OSError(errno.ELOOP, "Refusing symlinked output file", str(dst_file))
        if dst_file.exists() and dst_file.is_dir():
            raise IsADirectoryError(errno.EISDIR, "Output file path is a directory", str(dst_file))


def _save_webp_image(img: Image.Image, path: Path, *, method: int) -> Path:
    buf = io.BytesIO()
    img.save(buf, format="WEBP", lossless=True, method=method)
    atomic_write_bytes(path, buf.getvalue())
    return path


def _save_animated_webp(
    frames: list[Image.Image],
    path: Path,
    *,
    duration: list[int],
    method: int,
) -> Path:
    buf = io.BytesIO()
    frames[0].save(
        buf,
        format="WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=duration,
        loop=0,
        disposal=2,
        lossless=True,
        method=method,
    )
    atomic_write_bytes(path, buf.getvalue())
    return path


def _run_save_jobs(jobs: list[Callable[[], Path]]) -> list[Path]:
    """Execute WebP save jobs concurrently and return paths in submission order."""
    if not jobs:
        return []
    with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as executor:
        futures = [executor.submit(job) for job in jobs]
        return [future.result() for future in futures]


def _process_sheet_cell(
    row: int,
    col: int,
    cell: Image.Image,
    *,
    bg_rgb: np.ndarray | None,
    tolerance: int,
    no_upscale: bool,
    native_size: tuple[int, int],
    is_small_source: bool,
) -> tuple[int, int, Image.Image, Image.Image | None]:
    """Remove outer background and resize a single spritesheet cell."""
    if bg_rgb is not None:
        cell = remove_outer_bg(cell, bg_rgb, tolerance)

    native_cell: Image.Image | None = None
    if no_upscale:
        native_cell = (
            cell if cell.size == native_size else cell.resize(native_size, Image.Resampling.LANCZOS)
        )

    resized = (
        cell
        if cell.size == (CELL_WIDTH, CELL_HEIGHT)
        else cell.resize((CELL_WIDTH, CELL_HEIGHT), Image.Resampling.LANCZOS)
    )
    if is_small_source:
        resized = ImageEnhance.Sharpness(resized).enhance(1.25)
    return row, col, resized, native_cell


def convert_sheet(
    input_path: Path,
    out_dir: Path,
    *,
    bg_mode: str = "auto",
    tolerance: int = 28,
    no_upscale: bool = False,
    webp_method: int = 0,
) -> list[Path]:
    """Slice an 8x11 spritesheet into a 1536x2288 RGBA atlas and 9 animated WebP files."""
    method = _validate_webp_method(webp_method)
    if isinstance(tolerance, bool) or not isinstance(tolerance, int) or not (0 <= tolerance <= 255):
        raise ValueError(f"tolerance must be an integer between 0 and 255, got {tolerance!r}")
    if out_dir.exists() and not out_dir.is_dir():
        raise ValueError(f"Output path exists and is not a directory: {out_dir}")
    with _open_source_image(input_path) as source:
        img = source.convert("RGBA")

    if img.width < GRID_COLS or img.height < GRID_ROWS:
        raise ValueError(
            f"Spritesheet {input_path} is too small ({img.width}x{img.height}); "
            f"minimum supported size is {GRID_COLS}x{GRID_ROWS} pixels"
        )

    bg_rgb = detect_bg_color(img, bg_mode)
    planned_rel_paths = [Path("spritesheet.webp")] + [
        Path(f"{ANIMATION_FILENAMES[state]}.webp") for state in ANIMATIONS
    ]
    _preflight_output_paths(out_dir, planned_rel_paths)
    ensure_private_dir(out_dir)

    native_w = max(1, round(img.width / GRID_COLS))
    native_h = max(1, round(img.height / GRID_ROWS))
    is_small_source = native_w < CELL_WIDTH or native_h < CELL_HEIGHT

    atlas = Image.new("RGBA", (ATLAS_WIDTH, ATLAS_HEIGHT), (0, 0, 0, 0))
    native_cells: dict[tuple[int, int], Image.Image] = {}

    cell_jobs: list[tuple[int, int, Image.Image]] = []
    for spec in ANIMATIONS.values():
        row = spec.row
        y1 = round(row * img.height / GRID_ROWS)
        y2 = round((row + 1) * img.height / GRID_ROWS)
        for col in range(len(spec.frame_times_ms)):
            x1 = round(col * img.width / GRID_COLS)
            x2 = round((col + 1) * img.width / GRID_COLS)
            cell_jobs.append((row, col, img.crop((x1, y1, x2, y2))))

    if cell_jobs:
        worker = partial(
            _process_sheet_cell,
            bg_rgb=bg_rgb,
            tolerance=tolerance,
            no_upscale=no_upscale,
            native_size=(native_w, native_h),
            is_small_source=is_small_source,
        )
        with ThreadPoolExecutor(max_workers=min(4, len(cell_jobs))) as executor:
            futures = [executor.submit(worker, row, col, cell) for row, col, cell in cell_jobs]
            processed_cells = [future.result() for future in futures]

        for row, col, resized, native_cell in processed_cells:
            if native_cell is not None:
                native_cells[(row, col)] = native_cell
            atlas.paste(resized, (col * CELL_WIDTH, row * CELL_HEIGHT))

    atlas_path = out_dir / "spritesheet.webp"
    save_jobs: list[Callable[[], Path]] = [
        partial(_save_webp_image, atlas, atlas_path, method=method)
    ]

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
        save_jobs.append(
            partial(
                _save_animated_webp,
                frames,
                anim_path,
                duration=list(spec.frame_times_ms),
                method=method,
            )
        )

    return _run_save_jobs(save_jobs)


def despill_green(rgba: np.ndarray) -> np.ndarray:
    """Suppress green chroma spill on pixels adjacent to transparency."""
    out = rgba.copy()
    alpha = out[:, :, 3]
    transparent = alpha == 0
    h, w = transparent.shape
    if h == 0 or w == 0:
        return out
    padded_h = np.pad(transparent, ((0, 0), (2, 2)), mode="constant", constant_values=False)
    dilated_h = (
        padded_h[:, 0:w]
        | padded_h[:, 1 : w + 1]
        | padded_h[:, 2 : w + 2]
        | padded_h[:, 3 : w + 3]
        | padded_h[:, 4 : w + 4]
    )
    padded_v = np.pad(dilated_h, ((2, 2), (0, 0)), mode="constant", constant_values=False)
    near_transparent = (
        padded_v[0:h, :]
        | padded_v[1 : h + 1, :]
        | padded_v[2 : h + 2, :]
        | padded_v[3 : h + 3, :]
        | padded_v[4 : h + 4, :]
    )

    edge = (~transparent) & near_transparent
    if not np.any(edge):
        return out

    r = out[:, :, 0].astype(np.int16)
    g = out[:, :, 1].astype(np.int16)
    b = out[:, :, 2].astype(np.int16)
    limit = np.maximum(r, b) + 12
    spill = edge & (g > limit)
    out[:, :, 1] = np.where(spill, np.clip(limit, 0, 255), out[:, :, 1])
    return out


def _remove_chroma_green_bg(img: Image.Image, bg_rgb: np.ndarray, tolerance: int) -> Image.Image:
    rgba = np.array(img.convert("RGBA"))
    rgb = rgba[:, :, :3].astype(np.int16)
    dist = np.max(np.abs(rgb - bg_rgb.astype(np.int16)), axis=2)
    chroma_bg = (bg_rgb[1] > int(bg_rgb[0]) + 60) and (bg_rgb[1] > int(bg_rgb[2]) + 60)
    if chroma_bg:
        g_excess = rgb[:, :, 1] - np.maximum(rgb[:, :, 0], rgb[:, :, 2])
        is_green_bg = (rgb[:, :, 1] > 140) & (g_excess > 65)
        # Exterior BFS also clears dark green floor shadows that otherwise bridge poses.
        is_green_shadow = (
            (rgb[:, :, 1] > 30) & (g_excess > 18) & (np.maximum(rgb[:, :, 0], rgb[:, :, 2]) < 110)
        )
        is_bg = (dist <= tolerance) | is_green_bg | is_green_shadow
    else:
        is_green_bg = False
        is_bg = dist <= tolerance

    exterior = _flood_fill_exterior(is_bg)
    rgba[exterior, 3] = 0

    if isinstance(is_green_bg, np.ndarray):
        rgba[is_green_bg, 3] = 0

    alpha = rgba[:, :, 3]
    transparent = alpha == 0
    padded = np.pad(transparent, 1, mode="constant", constant_values=False)
    border_opaque = (~transparent) & (
        padded[:-2, 1:-1] | padded[2:, 1:-1] | padded[1:-1, :-2] | padded[1:-1, 2:]
    )
    edge_dist = np.minimum(
        dist,
        np.maximum(0, 120 - (rgb[:, :, 1] - np.maximum(rgb[:, :, 0], rgb[:, :, 2]))),
    )
    soft_mask = border_opaque & (edge_dist <= (tolerance + 16))
    if np.any(soft_mask):
        factors = np.clip((edge_dist[soft_mask].astype(np.float64) - tolerance) / 16.0, 0.0, 1.0)
        rgba[soft_mask, 3] = (rgba[soft_mask, 3].astype(np.float64) * factors).astype(np.uint8)

    return Image.fromarray(despill_green(rgba), mode="RGBA")


def segment_strip_frames(
    img: Image.Image,
    *,
    bg_rgb: np.ndarray,
    tolerance: int = 55,
) -> list[Image.Image]:
    """Segment a horizontal Flow strip into tight RGBA character frames."""
    cleaned = _remove_chroma_green_bg(img, bg_rgb, tolerance)
    alpha = np.array(cleaned)[:, :, 3]
    col_fg = alpha.max(axis=0) > 16

    # Bridge tiny 1-3px gaps so detached hair tips stay with their pose.
    bridged = col_fg.copy()
    in_gap = False
    gap_start = 0
    for x in range(len(bridged)):
        if not bridged[x] and not in_gap and x > 0 and bridged[x - 1]:
            in_gap = True
            gap_start = x
        elif bridged[x] and in_gap:
            if x - gap_start <= 3:
                bridged[gap_start:x] = True
            in_gap = False

    spans: list[tuple[int, int]] = []
    start: int | None = None
    for x, active in enumerate(bridged):
        if active and start is None:
            start = x
        elif not active and start is not None:
            spans.append((start, x))
            start = None
    if start is not None:
        spans.append((start, len(bridged)))

    min_width = max(12, img.height // 8)
    frames: list[Image.Image] = []
    for x0, x1 in spans:
        if x1 - x0 < min_width:
            continue
        sub_alpha = alpha[:, x0:x1]
        ys = np.where(sub_alpha.max(axis=1) > 16)[0]
        if len(ys) == 0:
            continue
        y0, y1 = int(ys[0]), int(ys[-1]) + 1
        frames.append(cleaned.crop((x0, y0, x1, y1)))
    return frames


def fit_cell_bottom_center(
    frame: Image.Image,
    width: int = CELL_WIDTH,
    height: int = CELL_HEIGHT,
    bottom_pad: int = 4,
    fixed_scale: float | None = None,
) -> Image.Image:
    """Scale and anchor a tight RGBA frame at bottom-center inside a sprite cell."""
    max_w = width - 12
    max_h = height - 12
    scale = (
        fixed_scale
        if fixed_scale is not None
        else min(max_w / max(1, frame.width), max_h / max(1, frame.height))
    )
    scale = min(scale, max_w / max(1, frame.width), max_h / max(1, frame.height))
    nw = max(1, round(frame.width * scale))
    nh = max(1, round(frame.height * scale))
    resized = frame.resize((nw, nh), Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    x = (width - nw) // 2
    y = max(0, height - bottom_pad - nh)
    cell.paste(resized, (x, y), resized)
    return cell


_STRIP_PREFIX_MAP: dict[str, PetState] = {
    "01_idle": PetState.IDLE,
    "02_walk_right": PetState.RUNNING_RIGHT,
    "03_waving": PetState.WAVING,
    "04_jumping": PetState.JUMPING,
    "05_failed": PetState.FAILED,
    "06_waiting": PetState.WAITING,
    "07_coding": PetState.CODING,
    "08_review": PetState.REVIEW,
}

_VARIANT_TRIGGERS: dict[tuple[PetState, str], tuple[str, ...]] = {
    (PetState.CODING, "v2"): ("PreToolUse:run_command", "PreToolUse:bash"),
    (PetState.CODING, "v3"): ("PreToolUse:edit", "PreToolUse:write"),
    (PetState.REVIEW, "v2"): ("PostToolUse",),
    (PetState.FAILED, "v2"): ("PostToolUse:error", "Stop:error"),
    (PetState.JUMPING, "v2"): ("click",),
    (PetState.WAVING, "v2"): ("SessionStart",),
}


def _classify_strip(path: Path) -> tuple[PetState, str] | None:
    stem = path.stem
    for prefix, state in _STRIP_PREFIX_MAP.items():
        if not stem.startswith(prefix):
            continue
        rest = stem[len(prefix) :]
        m = re.match(r"^(?:_?(v\d+)|_(2))_[0-9a-fA-F]+$", rest, re.IGNORECASE)
        if m:
            ver = (m.group(1) or f"v{m.group(2)}").lower()
            return state, ver
        if re.match(r"^_[0-9a-fA-F]+$", rest):
            return state, "v1"
    return None


def _pick_uniform_frames(frames: list[Image.Image], target_count: int) -> list[Image.Image]:
    if target_count <= 0 or not frames:
        return []
    if target_count == 1:
        return [frames[0]]
    if len(frames) <= target_count:
        return frames
    return [frames[round(i * (len(frames) - 1) / (target_count - 1))] for i in range(target_count)]


def _extract_strip_job(
    state: PetState, ver: str, src_path: Path
) -> tuple[PetState, str, list[Image.Image]]:
    """Decode and segment a single Flow strip into uniformly sampled frames."""
    with _open_source_image_unchecked_pixels(src_path) as raw:
        bg_rgb = detect_bg_color(raw, "auto")
        if bg_rgb is None:
            return state, ver, []
        frames = segment_strip_frames(raw, bg_rgb=bg_rgb, tolerance=55)
    if not frames:
        return state, ver, []
    target_n = min(GRID_COLS, max(len(ANIMATIONS[state].frame_times_ms), len(frames)))
    picked = _pick_uniform_frames(frames, min(GRID_COLS, target_n))
    return state, ver, picked


def assemble_v2_pack(
    ref_dir: Path,
    out_dir: Path,
    *,
    pet_id: str,
    display_name: str,
    description: str,
    author: str = "",
    webp_method: int = 0,
) -> list[Path]:
    """Assemble a v2 pet pack (1536x2288 WebP + variants + pet.json) from Flow strips."""
    method = _validate_webp_method(webp_method)
    if not ref_dir.is_dir():
        raise ValueError(f"Reference strip directory not found or not a directory: {ref_dir}")
    grouped: dict[PetState, dict[str, Path]] = {}
    for file in sorted(ref_dir.iterdir()):
        if not file.is_file() or file.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
            continue
        classified = _classify_strip(file)
        if classified is None:
            continue
        state, ver = classified
        grouped.setdefault(state, {})[ver] = file

    strip_jobs: list[tuple[PetState, str, Path]] = [
        (state, ver, src_path)
        for state, versions in grouped.items()
        for ver, src_path in sorted(versions.items())
    ]

    extracted: dict[tuple[PetState, str], list[Image.Image]] = {}
    all_heights: list[int] = []
    if strip_jobs:
        with (
            _bounded_image_pixels(),
            ThreadPoolExecutor(max_workers=min(4, len(strip_jobs))) as executor,
        ):
            futures = [
                executor.submit(_extract_strip_job, state, ver, src_path)
                for state, ver, src_path in strip_jobs
            ]
            strip_results = [future.result() for future in futures]

        for state, ver, picked in strip_results:
            if not picked:
                continue
            extracted[(state, ver)] = picked
            if ver == "v1":
                all_heights.extend(f.height for f in picked)

    if not extracted:
        raise ValueError(f"No valid animation strip frames found in {ref_dir}")

    planned_rel_paths: list[Path] = []
    for state in ANIMATIONS:
        src_state = PetState.RUNNING_RIGHT if state == PetState.RUNNING_LEFT else state
        versions = grouped.get(src_state, {})
        for ver in sorted(v for v in versions if v != "v1"):
            if extracted.get((src_state, ver), []):
                planned_rel_paths.append(Path(f"variants/{state.value}_{ver}.webp"))
    planned_rel_paths.extend([Path("spritesheet.webp"), Path("pet.json")])
    _preflight_output_paths(
        out_dir,
        planned_rel_paths,
        managed_subdirs=[Path("variants")],
    )

    base_scale = (CELL_HEIGHT - 16) / max(all_heights) if all_heights else 1.0

    ensure_private_dir(out_dir)
    variants_dir = out_dir / "variants"
    ensure_private_dir(variants_dir)

    atlas = Image.new("RGBA", (ATLAS_WIDTH, ATLAS_HEIGHT), (0, 0, 0, 0))
    save_jobs: list[Callable[[], Path]] = []
    variants_meta: dict[str, list[dict]] = {}

    for state, spec in ANIMATIONS.items():
        src_state = PetState.RUNNING_RIGHT if state == PetState.RUNNING_LEFT else state
        v1_frames = extracted.get((src_state, "v1"), [])
        if v1_frames:
            max_w = max(f.width for f in v1_frames)
            max_h = max(f.height for f in v1_frames)
            strip_scale = min((CELL_WIDTH - 14) / max(1, max_w), (CELL_HEIGHT - 14) / max(1, max_h))
        else:
            strip_scale = base_scale
        for col, frame in enumerate(v1_frames[:GRID_COLS]):
            oriented = (
                frame.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
                if state == PetState.RUNNING_LEFT
                else frame
            )
            cell = fit_cell_bottom_center(oriented, fixed_scale=strip_scale)
            atlas.paste(cell, (col * CELL_WIDTH, spec.row * CELL_HEIGHT))

        versions = grouped.get(src_state, {})
        for ver in sorted(v for v in versions if v != "v1"):
            v_frames = extracted.get((src_state, ver), [])
            if not v_frames:
                continue
            vmax_w = max(f.width for f in v_frames)
            vmax_h = max(f.height for f in v_frames)
            v_scale = min((CELL_WIDTH - 14) / max(1, vmax_w), (CELL_HEIGHT - 14) / max(1, vmax_h))
            strip_img = Image.new("RGBA", (len(v_frames) * CELL_WIDTH, CELL_HEIGHT), (0, 0, 0, 0))
            for col, frame in enumerate(v_frames):
                oriented = (
                    frame.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
                    if state == PetState.RUNNING_LEFT
                    else frame
                )
                cell = fit_cell_bottom_center(oriented, fixed_scale=v_scale)
                strip_img.paste(cell, (col * CELL_WIDTH, 0))
            rel_path = f"variants/{state.value}_{ver}.webp"
            out_variant = out_dir / rel_path
            save_jobs.append(partial(_save_webp_image, strip_img, out_variant, method=method))
            triggers = list(_VARIANT_TRIGGERS.get((state, ver), ()))
            variants_meta.setdefault(state.value, []).append(
                {
                    "id": ver,
                    "path": rel_path,
                    "frames": len(v_frames),
                    "triggers": triggers,
                }
            )

    atlas_path = out_dir / "spritesheet.webp"
    save_jobs.append(partial(_save_webp_image, atlas, atlas_path, method=method))
    written = _run_save_jobs(save_jobs)

    manifest_payload: dict = {
        "id": pet_id,
        "displayName": display_name,
        "description": description,
        "spriteVersionNumber": 2,
        "spritesheetPath": "spritesheet.webp",
    }
    if author:
        manifest_payload["author"] = author
    if variants_meta:
        manifest_payload["variants"] = variants_meta

    manifest_path = out_dir / "pet.json"
    atomic_write_text(
        manifest_path,
        json.dumps(manifest_payload, indent=2) + "\n",
        encoding="utf-8",
    )
    written.append(manifest_path)
    return written
