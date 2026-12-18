from collections import deque
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, UnidentifiedImageError

from deskpet import spritesheet
from deskpet.spritesheet import (
    _flood_fill_exterior,
    _remove_chroma_green_bg,
    assemble_v2_pack,
    convert_sheet,
    despill_green,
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
