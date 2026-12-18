from pathlib import Path

import numpy as np
import pytest
from PIL import Image, UnidentifiedImageError

from deskpet import spritesheet
from deskpet.spritesheet import (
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
