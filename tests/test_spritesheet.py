import errno
import io
import os
from collections import deque
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, UnidentifiedImageError

from deskpet import spritesheet
from deskpet.models import (
    ANIMATIONS,
    ATLAS_HEIGHT,
    ATLAS_WIDTH,
    CELL_HEIGHT,
    CELL_WIDTH,
    GRID_COLS,
    GRID_ROWS,
)
from deskpet.spritesheet import (
    _flood_fill_exterior,
    _remove_chroma_green_bg,
    assemble_v2_pack,
    convert_sheet,
    despill_green,
    detect_bg_color,
    fit_cell_bottom_center,
    remove_outer_bg,
    segment_strip_frames,
)


def test_remove_outer_bg_preserves_interior_dark_pixels():
    img = Image.new("RGBA", (20, 20), (0, 0, 0, 255))
    for y in range(6, 15):
        for x in range(6, 15):
            img.putpixel((x, y), (255, 255, 255, 255))
    img.putpixel((10, 10), (0, 0, 0, 255))
    cleaned = remove_outer_bg(img, np.array([0, 0, 0], dtype=np.uint8), tolerance=20)
    assert cleaned.getpixel((0, 0))[3] == 0
    assert cleaned.getpixel((10, 10))[3] == 255


def test_convert_sheet_produces_atlas_and_nine_animations(tmp_path: Path):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src)
    out = tmp_path / "out"
    outputs = convert_sheet(src, out, bg_mode="white", no_upscale=True)
    assert (out / "spritesheet.webp").is_file()
    with Image.open(out / "spritesheet.webp") as atlas:
        assert atlas.size == (1536, 2288)
    assert len(outputs) == 10


def test_segment_and_convert_flow_strip():
    strip = Image.new("RGB", (600, 100), (0, 255, 0))
    for i in range(5):
        x0 = 20 + i * 115
        for y in range(20, 85):
            for x in range(x0, x0 + 60):
                strip.putpixel((x, y), (220, 120, 90))
    frames = segment_strip_frames(strip, bg_rgb=np.array([0, 255, 0], dtype=np.uint8))
    assert len(frames) == 5
    for frame in frames:
        assert frame.mode == "RGBA"
        fitted = fit_cell_bottom_center(frame)
        assert fitted.size == (192, 208)
        assert fitted.getpixel((0, 0))[3] == 0


def test_despill_green_removes_halo_without_mutating_interior():
    arr = np.zeros((10, 10, 4), dtype=np.uint8)
    arr[2:8, 2:8] = [180, 120, 90, 255]
    # Border pixel adjacent to transparent background with strong green spill
    arr[2, 2] = [80, 240, 70, 255]
    out = despill_green(arr)
    assert out[2, 2, 1] <= 92
    assert tuple(out[5, 5]) == (180, 120, 90, 255)


def test_segment_strip_frames_ignores_dark_green_floor_shadow():
    strip = Image.new("RGB", (400, 100), (2, 255, 4))
    # Dark green floor shadow bridging two poses horizontally
    for y in range(78, 86):
        for x in range(20, 360):
            strip.putpixel((x, y), (18, 60, 0))
    for x0 in (30, 220):
        for y in range(20, 82):
            for x in range(x0, x0 + 60):
                strip.putpixel((x, y), (220, 120, 90))
    frames = segment_strip_frames(strip, bg_rgb=np.array([2, 255, 4], dtype=np.uint8))
    assert len(frames) == 2


@pytest.mark.parametrize(
    ("ext", "fmt"),
    [
        (".webp", "WEBP"),
        (".png", "PNG"),
        (".jpg", "JPEG"),
    ],
)
def test_convert_sheet_accepts_allowed_formats(tmp_path: Path, ext: str, fmt: str):
    src = tmp_path / f"sheet{ext}"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src, format=fmt)
    out = tmp_path / f"out_{fmt.lower()}"
    outputs = convert_sheet(src, out, bg_mode="white", no_upscale=True)
    assert (out / "spritesheet.webp").is_file()
    assert len(outputs) == 10


@pytest.mark.parametrize("filename", ["sheet.bmp", "sheet.png"])
def test_convert_sheet_rejects_unsupported_format(tmp_path: Path, filename: str):
    src = tmp_path / filename
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src, format="BMP")
    with pytest.raises(UnidentifiedImageError):
        convert_sheet(src, tmp_path / "out", bg_mode="white", no_upscale=True)


def test_convert_sheet_rejects_oversized_file(tmp_path: Path, monkeypatch):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src, format="PNG")
    monkeypatch.setattr(spritesheet, "MAX_SOURCE_IMAGE_BYTES", src.stat().st_size - 1)
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        convert_sheet(src, tmp_path / "out", bg_mode="white", no_upscale=True)


def test_convert_sheet_rejects_decompression_bomb_and_preserves_stricter_limit(
    tmp_path: Path, monkeypatch
):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src, format="PNG")

    # 80 * 110 = 8800 pixels > 2 * 1000 triggers DecompressionBombError
    monkeypatch.setattr(spritesheet, "MAX_SOURCE_IMAGE_PIXELS", 1000)
    with pytest.raises(Image.DecompressionBombError):
        convert_sheet(src, tmp_path / "out", bg_mode="white", no_upscale=True)

    # Stricter caller-configured MAX_IMAGE_PIXELS must be preserved and restored
    monkeypatch.setattr(spritesheet, "MAX_SOURCE_IMAGE_PIXELS", 40_000_000)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    with pytest.raises(Image.DecompressionBombError):
        convert_sheet(src, tmp_path / "out", bg_mode="white", no_upscale=True)
    assert Image.MAX_IMAGE_PIXELS == 1000


def test_assemble_v2_pack_rejects_unsupported_oversized_and_bomb(tmp_path: Path, monkeypatch):
    ref_dir = tmp_path / "ref"
    ref_dir.mkdir()
    out_dir = tmp_path / "out"

    # Disguised BMP with .png extension must be rejected by formats allowlist
    bad_strip = ref_dir / "01_idle_abcdef.png"
    Image.new("RGB", (200, 100), (0, 255, 0)).save(bad_strip, format="BMP")
    with pytest.raises(UnidentifiedImageError):
        assemble_v2_pack(
            ref_dir,
            out_dir,
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )

    # Valid PNG strip succeeds
    strip = Image.new("RGB", (200, 100), (0, 255, 0))
    for y in range(20, 85):
        for x in range(30, 90):
            strip.putpixel((x, y), (220, 120, 90))
    strip.save(bad_strip, format="PNG")

    written = assemble_v2_pack(
        ref_dir,
        out_dir,
        pet_id="test",
        display_name="Test",
        description="Test pet",
    )
    assert (out_dir / "spritesheet.webp") in written

    # Oversized file rejected
    monkeypatch.setattr(spritesheet, "MAX_SOURCE_IMAGE_BYTES", bad_strip.stat().st_size - 1)
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        assemble_v2_pack(
            ref_dir,
            out_dir,
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )
    monkeypatch.setattr(spritesheet, "MAX_SOURCE_IMAGE_BYTES", 50 * 1024 * 1024)

    # Decompression bomb rejected (200 * 100 = 20_000 pixels > 2 * 5_000)
    monkeypatch.setattr(spritesheet, "MAX_SOURCE_IMAGE_PIXELS", 5_000)
    with pytest.raises(Image.DecompressionBombError):
        assemble_v2_pack(
            ref_dir,
            out_dir,
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )


def test_convert_sheet_leaves_unused_cells_transparent_even_with_source_pixels(tmp_path: Path):
    # Create a source sheet where every cell (including unused cells) has an opaque red center
    # against a white background.
    src_img = Image.new("RGB", (80, 110), (255, 255, 255))
    for row in range(GRID_ROWS):
        for col in range(GRID_COLS):
            cx = col * 10 + 5
            cy = row * 10 + 5
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    src_img.putpixel((cx + dx, cy + dy), (220, 40, 40))

    src = tmp_path / "sheet.png"
    src_img.save(src)
    out = tmp_path / "out"
    outputs = convert_sheet(src, out, bg_mode="auto", no_upscale=True)
    assert len(outputs) == 10

    active_cells = {
        (spec.row, col) for spec in ANIMATIONS.values() for col in range(len(spec.frame_times_ms))
    }

    with Image.open(out / "spritesheet.webp") as atlas:
        assert atlas.size == (ATLAS_WIDTH, ATLAS_HEIGHT)
        assert atlas.mode == "RGBA"
        atlas_arr = np.array(atlas)

    for row in range(GRID_ROWS):
        for col in range(GRID_COLS):
            y0, y1 = row * CELL_HEIGHT, (row + 1) * CELL_HEIGHT
            x0, x1 = col * CELL_WIDTH, (col + 1) * CELL_WIDTH
            cell_alpha = atlas_arr[y0:y1, x0:x1, 3]
            if (row, col) in active_cells:
                assert np.any(cell_alpha > 0), f"Active cell ({row}, {col}) should be populated"
            else:
                assert np.all(cell_alpha == 0), f"Unused cell ({row}, {col}) must be transparent"


def test_convert_sheet_skips_noop_resize_for_native_atlas_size(tmp_path: Path, monkeypatch):
    src = tmp_path / "native.png"
    Image.new("RGBA", (ATLAS_WIDTH, ATLAS_HEIGHT), (255, 255, 255, 255)).save(src)
    out = tmp_path / "out"

    resize_calls = 0
    original_resize = Image.Image.resize

    def counting_resize(self, *args, **kwargs):
        nonlocal resize_calls
        resize_calls += 1
        return original_resize(self, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "resize", counting_resize)
    convert_sheet(src, out, bg_mode="none", no_upscale=True)
    assert resize_calls == 0


def test_detect_bg_color_auto_samples_top_left_across_modes():
    rgba_img = Image.new("RGBA", (8, 8), (12, 34, 56, 128))
    rgba_img.putpixel((7, 7), (200, 200, 200, 255))
    rgba_bg = detect_bg_color(rgba_img, "auto")
    assert rgba_bg is not None
    assert rgba_bg.dtype == np.uint8
    assert rgba_bg.shape == (3,)
    assert tuple(rgba_bg) == (12, 34, 56)

    rgb_img = Image.new("RGB", (8, 8), (78, 90, 123))
    rgb_img.putpixel((4, 4), (1, 2, 3))
    rgb_bg = detect_bg_color(rgb_img, "auto")
    assert rgb_bg is not None
    assert rgb_bg.dtype == np.uint8
    assert rgb_bg.shape == (3,)
    assert tuple(rgb_bg) == (78, 90, 123)

    palette_img = Image.new("P", (8, 8), 1)
    palette = [0] * (256 * 3)
    palette[3:6] = [17, 142, 233]
    palette_img.putpalette(palette)
    p_bg = detect_bg_color(palette_img, "auto")
    assert p_bg is not None
    assert p_bg.dtype == np.uint8
    assert p_bg.shape == (3,)
    assert tuple(p_bg) == (17, 142, 233)

    gray_img = Image.new("L", (8, 8), 164)
    gray_img.putpixel((3, 3), 20)
    l_bg = detect_bg_color(gray_img, "auto")
    assert l_bg is not None
    assert l_bg.dtype == np.uint8
    assert l_bg.shape == (3,)
    assert tuple(l_bg) == (164, 164, 164)


def _reference_bfs_exterior(is_bg: np.ndarray) -> np.ndarray:
    """Reference 4-connected exterior flood fill using collections.deque."""
    mask = np.asarray(is_bg, dtype=bool)
    h, w = mask.shape
    visited = np.zeros((h, w), dtype=bool)
    if h == 0 or w == 0:
        return visited

    queue: deque[tuple[int, int]] = deque()
    for x in range(w):
        for y in (0, h - 1):
            if mask[y, x] and not visited[y, x]:
                visited[y, x] = True
                queue.append((y, x))
    for y in range(h):
        for x in (0, w - 1):
            if mask[y, x] and not visited[y, x]:
                visited[y, x] = True
                queue.append((y, x))

    while queue:
        cy, cx = queue.popleft()
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < h and 0 <= nx < w and not visited[ny, nx] and mask[ny, nx]:
                visited[ny, nx] = True
                queue.append((ny, nx))
    return visited


@pytest.mark.parametrize(
    "mask",
    [
        np.zeros((0, 0), dtype=bool),
        np.zeros((0, 5), dtype=bool),
        np.zeros((5, 0), dtype=bool),
        np.array([[True]], dtype=bool),
        np.array([[False]], dtype=bool),
        np.array([[True, False, True, True, False]], dtype=bool),
        np.array([[True], [False], [True], [False]], dtype=bool),
        np.array([[True, False, True], [False, True, False]], dtype=bool),
        np.ones((12, 15), dtype=bool),
        np.zeros((12, 15), dtype=bool),
    ],
)
def test_flood_fill_exterior_fast_paths_and_edge_shapes(mask: np.ndarray):
    got = _flood_fill_exterior(mask)
    expected = _reference_bfs_exterior(mask)
    assert got.dtype == bool
    assert got.shape == mask.shape
    np.testing.assert_array_equal(got, expected)


def test_flood_fill_exterior_no_border_seeds_interior_only():
    mask = np.zeros((9, 9), dtype=bool)
    mask[3:6, 3:6] = True
    got = _flood_fill_exterior(mask)
    np.testing.assert_array_equal(got, _reference_bfs_exterior(mask))
    assert not got.any()


def test_flood_fill_exterior_strict_4_connectivity_diagonal_gaps():
    # Diagonal chain from top-left border into an enclosed interior pocket must NOT leak.
    mask = np.zeros((7, 7), dtype=bool)
    mask[0, 0] = True
    mask[1, 1] = True
    mask[2, 2] = True
    mask[3:5, 3:5] = True

    got = _flood_fill_exterior(mask)
    expected = _reference_bfs_exterior(mask)
    np.testing.assert_array_equal(got, expected)
    assert got[0, 0]
    assert not got[1, 1]
    assert not got[3, 3]

    # Checkerboard pattern: only border True cells are reachable via 4-connectivity.
    checker = (np.indices((8, 9)).sum(axis=0) % 2) == 0
    np.testing.assert_array_equal(_flood_fill_exterior(checker), _reference_bfs_exterior(checker))


def test_flood_fill_exterior_interior_hole_and_spiral_corridor():
    # 1px-wide spiral corridor winding inward from the border, plus a sealed interior hole.
    mask = np.zeros((13, 13), dtype=bool)
    mask[0:9, 1] = True
    mask[8, 1:9] = True
    mask[2:9, 8] = True
    mask[2, 3:9] = True
    mask[2:7, 3] = True
    mask[6, 3:7] = True
    mask[4:7, 6] = True
    # Sealed interior pocket separated from both the spiral and outer borders by foreground walls
    mask[10, 5:8] = True

    got = _flood_fill_exterior(mask)
    expected = _reference_bfs_exterior(mask)
    np.testing.assert_array_equal(got, expected)
    assert got[4, 6]
    assert not got[10, 5:8].any()


def test_flood_fill_exterior_matches_reference_bfs_on_random_grids():
    rng = np.random.default_rng(42)
    for shape in ((5, 5), (17, 23), (32, 16), (64, 48)):
        for density in (0.15, 0.4, 0.6, 0.85):
            mask = rng.random(shape) < density
            got = _flood_fill_exterior(mask)
            expected = _reference_bfs_exterior(mask)
            np.testing.assert_array_equal(got, expected)


def test_remove_outer_bg_edge_cases_and_diagonal_isolation():
    bg = np.array([0, 0, 0], dtype=np.uint8)

    # 1x1 background cell -> fully transparent
    one_bg = Image.new("RGBA", (1, 1), (0, 0, 0, 255))
    assert remove_outer_bg(one_bg, bg, tolerance=10).getpixel((0, 0))[3] == 0

    # 1x1 foreground cell -> preserved opaque
    one_fg = Image.new("RGBA", (1, 1), (200, 100, 50, 255))
    assert remove_outer_bg(one_fg, bg, tolerance=10).getpixel((0, 0))[3] == 255

    # All-background cell -> all transparent
    all_bg = Image.new("RGBA", (16, 12), (5, 5, 5, 255))
    arr_all_bg = np.array(remove_outer_bg(all_bg, bg, tolerance=10))
    assert np.all(arr_all_bg[:, :, 3] == 0)

    # Interior hole touching exterior only diagonally stays opaque, while exterior halo softens
    arr = np.full((11, 11, 4), (255, 255, 255, 255), dtype=np.uint8)
    arr[0, :] = (0, 0, 0, 255)
    arr[-1, :] = (0, 0, 0, 255)
    arr[:, 0] = (0, 0, 0, 255)
    arr[:, -1] = (0, 0, 0, 255)
    # Create a 1px diagonal-only bridge at (1, 1) -> (2, 2) -> (3, 3) into interior hole
    arr[1, 1] = (255, 255, 255, 255)
    arr[2, 2] = (0, 0, 0, 255)
    arr[3:8, 3:8] = (255, 255, 255, 255)
    arr[5, 5] = (0, 0, 0, 255)
    # Halo pixel adjacent to exterior border within tolerance + 20 (tolerance=10, dist=20)
    arr[1, 5] = (20, 20, 20, 255)

    cleaned = np.array(remove_outer_bg(Image.fromarray(arr, mode="RGBA"), bg, tolerance=10))
    assert cleaned[0, 0, 3] == 0
    assert cleaned[2, 2, 3] == 255
    assert cleaned[5, 5, 3] == 255
    assert 0 < cleaned[1, 5, 3] < 255


def test_remove_chroma_green_bg_matches_reference_bfs_on_strip():
    bg = np.array([2, 250, 4], dtype=np.uint8)
    arr = np.full((24, 60, 4), (2, 250, 4, 255), dtype=np.uint8)
    # Two character blocks with a dark-green floor shadow connecting them externally
    arr[18:22, 6:54] = (18, 60, 0, 255)
    arr[4:20, 8:24] = (210, 120, 95, 255)
    arr[4:20, 36:52] = (190, 130, 110, 255)
    # Enclosed dark-green shadow pixel inside character 1 (not bright green, must stay opaque)
    arr[10:13, 14:17] = (18, 60, 0, 255)
    # Enclosed bright chroma-green pixel inside character 2 (cleared by global is_green_bg)
    arr[10:12, 42:44] = (5, 245, 5, 255)

    img = Image.fromarray(arr, mode="RGBA")
    cleaned = np.array(_remove_chroma_green_bg(img, bg, tolerance=55))

    # Exterior green & exterior floor shadow cleared
    assert cleaned[0, 0, 3] == 0
    assert cleaned[20, 30, 3] == 0
    # Enclosed dark-green interior pixel preserved (4-connected exterior only)
    assert cleaned[11, 15, 3] == 255
    # Enclosed bright chroma-green pixel cleared by is_green_bg step
    assert cleaned[10, 42, 3] == 0
    # Character body preserved
    assert cleaned[8, 12, 3] == 255
    assert cleaned[8, 40, 3] == 255


@pytest.mark.parametrize("webp_method", [0, 4])
def test_convert_sheet_webp_method_and_deterministic_order(
    tmp_path: Path, monkeypatch, webp_method: int
):
    from deskpet.models import ANIMATIONS
    from deskpet.spritesheet import ANIMATION_FILENAMES

    src = tmp_path / "sheet.png"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src)
    out = tmp_path / f"out_{webp_method}"

    recorded_methods: list[int | None] = []
    orig_save = Image.Image.save

    def spy_save(self, fp, format=None, **params):
        assert isinstance(fp, io.BytesIO)
        recorded_methods.append(params.get("method"))
        return orig_save(self, fp, format=format, **params)

    monkeypatch.setattr(Image.Image, "save", spy_save)

    outputs = convert_sheet(src, out, bg_mode="white", no_upscale=True, webp_method=webp_method)

    expected = [out / "spritesheet.webp"] + [
        out / f"{ANIMATION_FILENAMES[state]}.webp" for state in ANIMATIONS
    ]
    assert outputs == expected
    assert len(recorded_methods) == 10
    assert all(method == webp_method for method in recorded_methods)
    for path in outputs:
        assert path.is_file()


@pytest.mark.parametrize("bad_method", [-1, 7, True])
def test_convert_sheet_rejects_invalid_webp_method(tmp_path: Path, bad_method):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src)
    with pytest.raises(ValueError, match="Unsupported webp_method"):
        convert_sheet(src, tmp_path / "out", webp_method=bad_method)


@pytest.mark.parametrize("bad_method", [-1, 7, True])
def test_assemble_v2_pack_rejects_invalid_webp_method(tmp_path: Path, bad_method):
    ref_dir = tmp_path / "ref"
    ref_dir.mkdir()
    with pytest.raises(ValueError, match="Unsupported webp_method"):
        assemble_v2_pack(
            ref_dir,
            tmp_path / "out",
            pet_id="test",
            display_name="Test",
            description="Test pet",
            webp_method=bad_method,
        )


@pytest.mark.parametrize("webp_method", [0, 4])
def test_assemble_v2_pack_forwards_webp_method_and_preserves_order(
    tmp_path: Path, monkeypatch, webp_method: int
):
    ref_dir = tmp_path / "ref"
    ref_dir.mkdir()
    out_dir = tmp_path / f"out_{webp_method}"
    strip = Image.new("RGB", (200, 100), (0, 255, 0))
    for y in range(20, 85):
        for x in range(30, 90):
            strip.putpixel((x, y), (220, 120, 90))
    strip.save(ref_dir / "01_idle_abcdef.png", format="PNG")
    strip.save(ref_dir / "07_coding_v2_abcdef.png", format="PNG")

    recorded_methods: list[int | None] = []
    orig_save = Image.Image.save

    def spy_save(self, fp, format=None, **params):
        assert isinstance(fp, io.BytesIO)
        recorded_methods.append(params.get("method"))
        return orig_save(self, fp, format=format, **params)

    monkeypatch.setattr(Image.Image, "save", spy_save)

    written = assemble_v2_pack(
        ref_dir,
        out_dir,
        pet_id="test",
        display_name="Test",
        description="Test pet",
        webp_method=webp_method,
    )

    assert written == [
        out_dir / "variants" / "coding_v2.webp",
        out_dir / "spritesheet.webp",
        out_dir / "pet.json",
    ]
    assert len(recorded_methods) == 2
    assert all(method == webp_method for method in recorded_methods)


def test_convert_sheet_rejects_missing_and_directory_input(tmp_path: Path):
    out_dir = tmp_path / "out"
    with pytest.raises(ValueError, match="not found"):
        convert_sheet(tmp_path / "missing.png", out_dir)
    assert not out_dir.exists()

    input_dir = tmp_path / "as_dir"
    input_dir.mkdir()
    with pytest.raises(ValueError, match="not a regular file"):
        convert_sheet(input_dir, out_dir)
    assert not out_dir.exists()


def test_convert_sheet_rejects_corrupt_image_without_creating_out_dir(tmp_path: Path):
    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(b"not a valid png image")
    out_dir = tmp_path / "out"
    with pytest.raises(UnidentifiedImageError):
        convert_sheet(corrupt, out_dir)
    assert not out_dir.exists()


@pytest.mark.parametrize("size", [(7, 11), (8, 10), (1, 1)])
def test_convert_sheet_rejects_tiny_dimensions_without_creating_out_dir(
    tmp_path: Path, size: tuple[int, int]
):
    src = tmp_path / "tiny.png"
    Image.new("RGB", size, (255, 255, 255)).save(src, format="PNG")
    out_dir = tmp_path / "out"
    with pytest.raises(ValueError, match="minimum supported size is 8x11"):
        convert_sheet(src, out_dir, bg_mode="white")
    assert not out_dir.exists()


def test_convert_sheet_accepts_exact_minimum_8x11_dimensions(tmp_path: Path):
    src = tmp_path / "min_sheet.png"
    Image.new("RGB", (8, 11), (255, 255, 255)).save(src, format="PNG")
    out_dir = tmp_path / "out"
    outputs = convert_sheet(src, out_dir, bg_mode="white", no_upscale=True)
    assert len(outputs) == 10
    with Image.open(out_dir / "spritesheet.webp") as atlas:
        assert atlas.size == (1536, 2288)


def test_convert_sheet_rejects_output_file_collision(tmp_path: Path):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src, format="PNG")
    out_file = tmp_path / "existing_file"
    out_file.write_text("collision", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        convert_sheet(src, out_file, bg_mode="white")
    assert out_file.read_text(encoding="utf-8") == "collision"


@pytest.mark.parametrize("tolerance", [0, 255])
def test_convert_sheet_accepts_boundary_tolerance(tmp_path: Path, tolerance: int):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (8, 11), (255, 255, 255)).save(src, format="PNG")
    out_dir = tmp_path / f"out_{tolerance}"
    outputs = convert_sheet(src, out_dir, bg_mode="white", tolerance=tolerance, no_upscale=True)
    assert len(outputs) == 10


@pytest.mark.parametrize("tolerance", [-1, 256, True, False])
def test_convert_sheet_rejects_invalid_tolerance(tmp_path: Path, tolerance: int | bool):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (8, 11), (255, 255, 255)).save(src, format="PNG")
    out_dir = tmp_path / "out"
    with pytest.raises(ValueError, match="tolerance"):
        convert_sheet(src, out_dir, tolerance=tolerance)
    assert not out_dir.exists()


def test_pick_uniform_frames_edge_cases():
    frames = [Image.new("RGBA", (4, 4), (i, 0, 0, 255)) for i in range(5)]
    assert spritesheet._pick_uniform_frames(frames, 0) == []
    assert spritesheet._pick_uniform_frames(frames, -2) == []
    assert spritesheet._pick_uniform_frames([], 1) == []
    assert spritesheet._pick_uniform_frames(frames, 1) == [frames[0]]
    assert spritesheet._pick_uniform_frames(frames[:2], 5) == frames[:2]
    assert spritesheet._pick_uniform_frames(frames, 3) == [frames[0], frames[2], frames[4]]


def test_assemble_v2_pack_rejects_missing_ref_dir_empty_extraction_and_out_collision(
    tmp_path: Path,
):
    out_dir = tmp_path / "out"
    with pytest.raises(ValueError, match="not found or not a directory"):
        assemble_v2_pack(
            tmp_path / "missing_ref",
            out_dir,
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )
    assert not out_dir.exists()

    empty_ref = tmp_path / "empty_ref"
    empty_ref.mkdir()
    with pytest.raises(ValueError, match="No valid animation strip frames"):
        assemble_v2_pack(
            empty_ref,
            out_dir,
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )
    assert not out_dir.exists()

    valid_ref = tmp_path / "valid_ref"
    valid_ref.mkdir()
    strip = Image.new("RGB", (200, 100), (0, 255, 0))
    for y in range(20, 85):
        for x in range(30, 90):
            strip.putpixel((x, y), (220, 120, 90))
    strip.save(valid_ref / "01_idle_abcdef.png", format="PNG")

    out_file = tmp_path / "existing_out_file"
    out_file.write_text("occupied", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        assemble_v2_pack(
            valid_ref,
            out_file,
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )
    assert out_file.read_text(encoding="utf-8") == "occupied"


def test_convert_sheet_propagates_worker_oserror(tmp_path: Path, monkeypatch):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src)
    out = tmp_path / "out"

    orig_write = spritesheet.atomic_write_bytes

    def failing_write(path: Path, content: bytes, **kwargs):
        if path.name == "idle.webp":
            raise OSError("disk full")
        return orig_write(path, content, **kwargs)

    monkeypatch.setattr(spritesheet, "atomic_write_bytes", failing_write)

    with pytest.raises(OSError, match="disk full"):
        convert_sheet(src, out, bg_mode="white", no_upscale=True)


def _symlink_or_skip(target: Path, link_path: Path, *, target_is_directory: bool = False) -> None:
    try:
        os.symlink(target, link_path, target_is_directory=target_is_directory)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")


def _make_v2_ref_dir(tmp_path: Path) -> Path:
    ref_dir = tmp_path / "ref"
    ref_dir.mkdir(exist_ok=True)
    strip = Image.new("RGB", (200, 100), (0, 255, 0))
    for y in range(20, 85):
        for x in range(30, 90):
            strip.putpixel((x, y), (220, 120, 90))
    strip.save(ref_dir / "01_idle_abcdef.png", format="PNG")
    strip.save(ref_dir / "07_coding_v2_abcdef.png", format="PNG")
    return ref_dir


def test_convert_sheet_rejects_symlinked_out_dir_and_ancestor(tmp_path: Path):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src, format="PNG")

    real_dir = tmp_path / "real_out"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_out"
    _symlink_or_skip(real_dir, sym_dir, target_is_directory=True)

    with pytest.raises(OSError) as exc_info:
        convert_sheet(src, sym_dir, bg_mode="white", no_upscale=True)
    assert exc_info.value.errno == errno.ELOOP
    assert list(real_dir.iterdir()) == []

    nested_out = sym_dir / "nested"
    with pytest.raises(OSError) as exc_info:
        convert_sheet(src, nested_out, bg_mode="white", no_upscale=True)
    assert exc_info.value.errno == errno.ELOOP
    assert not (real_dir / "nested").exists()

    broken_sym = tmp_path / "broken_out"
    _symlink_or_skip(tmp_path / "nonexistent_target", broken_sym, target_is_directory=True)
    with pytest.raises(OSError) as exc_info:
        convert_sheet(src, broken_sym, bg_mode="white", no_upscale=True)
    assert exc_info.value.errno == errno.ELOOP


@pytest.mark.parametrize("target_name", ["spritesheet.webp", "idle.webp"])
def test_convert_sheet_rejects_symlinked_output_webp(tmp_path: Path, target_name: str):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src, format="PNG")

    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("do-not-overwrite", encoding="utf-8")

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _symlink_or_skip(sentinel, out_dir / target_name)

    with pytest.raises(OSError) as exc_info:
        convert_sheet(src, out_dir, bg_mode="white", no_upscale=True)
    assert exc_info.value.errno == errno.ELOOP
    assert sentinel.read_text(encoding="utf-8") == "do-not-overwrite"
    assert [p.name for p in out_dir.iterdir()] == [target_name]


def test_convert_sheet_rejects_directory_collision_at_output_file(tmp_path: Path):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src, format="PNG")

    out_dir = tmp_path / "out"
    (out_dir / "idle.webp").mkdir(parents=True)

    with pytest.raises(IsADirectoryError):
        convert_sheet(src, out_dir, bg_mode="white", no_upscale=True)
    assert not (out_dir / "spritesheet.webp").exists()


def test_assemble_v2_pack_rejects_symlinked_out_dir_ancestor_and_variants(tmp_path: Path):
    ref_dir = _make_v2_ref_dir(tmp_path)

    real_dir = tmp_path / "real_out"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_out"
    _symlink_or_skip(real_dir, sym_dir, target_is_directory=True)

    with pytest.raises(OSError) as exc_info:
        assemble_v2_pack(
            ref_dir,
            sym_dir,
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )
    assert exc_info.value.errno == errno.ELOOP
    assert list(real_dir.iterdir()) == []

    with pytest.raises(OSError) as exc_info:
        assemble_v2_pack(
            ref_dir,
            sym_dir / "pack",
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )
    assert exc_info.value.errno == errno.ELOOP
    assert not (real_dir / "pack").exists()

    out_with_sym_variants = tmp_path / "out_sym_variants"
    out_with_sym_variants.mkdir()
    external_variants = tmp_path / "external_variants"
    external_variants.mkdir()
    _symlink_or_skip(
        external_variants, out_with_sym_variants / "variants", target_is_directory=True
    )

    with pytest.raises(OSError) as exc_info:
        assemble_v2_pack(
            ref_dir,
            out_with_sym_variants,
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )
    assert exc_info.value.errno == errno.ELOOP
    assert list(external_variants.iterdir()) == []
    assert not (out_with_sym_variants / "spritesheet.webp").exists()
    assert not (out_with_sym_variants / "pet.json").exists()

    out_with_file_variants = tmp_path / "out_file_variants"
    out_with_file_variants.mkdir()
    (out_with_file_variants / "variants").write_text("not-a-dir", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        assemble_v2_pack(
            ref_dir,
            out_with_file_variants,
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )
    assert (out_with_file_variants / "variants").read_text(encoding="utf-8") == "not-a-dir"
    assert not (out_with_file_variants / "spritesheet.webp").exists()


@pytest.mark.parametrize(
    "rel_target",
    [
        Path("variants/coding_v2.webp"),
        Path("spritesheet.webp"),
        Path("pet.json"),
    ],
)
def test_assemble_v2_pack_rejects_symlinked_output_files(tmp_path: Path, rel_target: Path):
    ref_dir = _make_v2_ref_dir(tmp_path)
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("untouched", encoding="utf-8")

    out_dir = tmp_path / "out"
    dst = out_dir / rel_target
    dst.parent.mkdir(parents=True, exist_ok=True)
    _symlink_or_skip(sentinel, dst)

    with pytest.raises(OSError) as exc_info:
        assemble_v2_pack(
            ref_dir,
            out_dir,
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )
    assert exc_info.value.errno == errno.ELOOP
    assert sentinel.read_text(encoding="utf-8") == "untouched"
    if rel_target != Path("spritesheet.webp"):
        assert not (out_dir / "spritesheet.webp").exists()
    if rel_target != Path("pet.json"):
        assert not (out_dir / "pet.json").exists()


@pytest.mark.parametrize(
    "rel_target",
    [
        Path("variants/coding_v2.webp"),
        Path("spritesheet.webp"),
        Path("pet.json"),
    ],
)
def test_assemble_v2_pack_rejects_directory_collision_at_output_files(
    tmp_path: Path, rel_target: Path
):
    ref_dir = _make_v2_ref_dir(tmp_path)
    out_dir = tmp_path / "out"
    (out_dir / rel_target).mkdir(parents=True)

    with pytest.raises(IsADirectoryError):
        assemble_v2_pack(
            ref_dir,
            out_dir,
            pet_id="test",
            display_name="Test",
            description="Test pet",
        )
    if rel_target != Path("spritesheet.webp"):
        assert not (out_dir / "spritesheet.webp").exists()
    if rel_target != Path("pet.json"):
        assert not (out_dir / "pet.json").exists()
