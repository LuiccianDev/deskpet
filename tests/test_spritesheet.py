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
