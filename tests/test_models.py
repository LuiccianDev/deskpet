import json
from pathlib import Path

import pytest

from deskpet.models import (
    ANIMATIONS,
    ATLAS_HEIGHT,
    ATLAS_WIDTH,
    ManifestError,
    PetState,
    load_manifest,
)


def test_animations_cover_all_pet_states_with_unique_rows():
    assert set(ANIMATIONS.keys()) == set(PetState)
    rows = [spec.row for spec in ANIMATIONS.values()]
    assert rows == list(range(9))
    assert (ATLAS_WIDTH, ATLAS_HEIGHT) == (1536, 2288)


def test_load_manifest_parses_valid_json(tmp_path: Path):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": "kitsune",
                "displayName": "Kitsune",
                "description": "Fox companion",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "author": "xiang",
            }
        ),
        encoding="utf-8",
    )
    manifest = load_manifest(path)
    assert manifest.id == "kitsune"
    assert manifest.display_name == "Kitsune"
    assert manifest.sprite_version_number == 2
    assert manifest.author == "xiang"


def test_load_manifest_rejects_missing_fields(tmp_path: Path):
    path = tmp_path / "pet.json"
    path.write_text(json.dumps({"id": "broken"}), encoding="utf-8")
    with pytest.raises(ManifestError, match="displayName"):
        load_manifest(path)


def test_load_manifest_rejects_malformed_json(tmp_path: Path):
    path = tmp_path / "pet.json"
    path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ManifestError, match="Invalid JSON"):
        load_manifest(path)


def test_load_manifest_rejects_unsupported_sprite_version(tmp_path: Path):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": "old",
                "displayName": "Old",
                "description": "v1",
                "spriteVersionNumber": 1,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="spriteVersionNumber"):
        load_manifest(path)


def test_package_version_matches_manifests():
    import tomllib

    import deskpet

    root = Path(__file__).resolve().parents[1]
    pyproject_ver = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    plugin_ver = json.loads((root / "plugin" / "plugin.json").read_text(encoding="utf-8"))[
        "version"
    ]
    assert deskpet.__version__ == pyproject_ver == plugin_ver


def test_load_manifest_parses_optional_variants(tmp_path: Path):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "variants": {
                    "coding": [
                        {
                            "id": "v2",
                            "path": "variants/coding_v2.webp",
                            "frames": 6,
                            "triggers": ["PreToolUse:run_command"],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    manifest = load_manifest(path)
    assert "coding" in manifest.variants
    assert len(manifest.variants["coding"]) == 1
    var = manifest.variants["coding"][0]
    assert var.id == "v2"
    assert var.path == "variants/coding_v2.webp"
    assert var.frames == 6
    assert var.triggers == ("PreToolUse:run_command",)


def test_load_manifest_rejects_invalid_variant_state(tmp_path: Path):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "variants": {
                    "unknown_state": [{"id": "v2", "path": "variants/x.webp", "frames": 6}]
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="unknown_state"):
        load_manifest(path)


@pytest.mark.parametrize(
    "bad_id",
    [
        "../escape",
        "a/b",
        "--no-bridge",
        "-leading-hyphen",
        "_leading_underscore",
        "pet\nid",
        "pet\n",
        "has space",
        "",
        "a" * 65,
    ],
)
def test_load_manifest_rejects_unsafe_pet_ids(tmp_path: Path, bad_id: str):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": bad_id,
                "displayName": "Bad",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="invalid 'id'"):
        load_manifest(path)


@pytest.mark.parametrize(
    "bad_variant_id",
    ["../escape", "a/b", "--flag", "var\nid", "v" * 65],
)
def test_load_manifest_rejects_unsafe_variant_ids(tmp_path: Path, bad_variant_id: str):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "variants": {
                    "coding": [{"id": bad_variant_id, "path": "variants/x.webp", "frames": 6}]
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="invalid 'id'"):
        load_manifest(path)


def test_load_manifest_accepts_max_length_safe_id(tmp_path: Path):
    safe_id = "A" + "b0_-" * 15 + "xyz"
    assert len(safe_id) == 64
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": safe_id,
                "displayName": "Boundary",
                "description": "ok",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    manifest = load_manifest(path)
    assert manifest.id == safe_id


def test_load_manifest_rejects_oversized_file(tmp_path: Path):
    from deskpet.models import MAX_MANIFEST_BYTES

    path = tmp_path / "pet.json"
    base = json.dumps(
        {
            "id": "amber",
            "displayName": "Amber",
            "description": "",
            "spriteVersionNumber": 2,
            "spritesheetPath": "spritesheet.webp",
        }
    )
    padding = " " * (MAX_MANIFEST_BYTES - len(base.encode("utf-8")) + 1)
    path.write_text(base + padding, encoding="utf-8")
    assert path.stat().st_size == MAX_MANIFEST_BYTES + 1
    with pytest.raises(ManifestError, match="byte limit"):
        load_manifest(path)


def test_load_manifest_rejects_symlink_and_directory(tmp_path: Path):
    import os

    dir_path = tmp_path / "not_a_file"
    dir_path.mkdir()
    with pytest.raises(ManifestError, match="regular file"):
        load_manifest(dir_path)

    real_manifest = tmp_path / "real.json"
    real_manifest.write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    link_manifest = tmp_path / "pet.json"
    try:
        os.symlink(real_manifest, link_manifest)
    except OSError:
        pytest.skip("symlinks not permitted on this platform")

    with pytest.raises(ManifestError, match="regular file"):
        load_manifest(link_manifest)


def test_load_manifest_rejects_fifo_promptly(tmp_path: Path):
    import os
    import time

    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFOs not supported on this platform")

    fifo = tmp_path / "pet.json"
    os.mkfifo(fifo)
    start = time.monotonic()
    with pytest.raises(ManifestError, match="regular file"):
        load_manifest(fifo)
    assert time.monotonic() - start < 1.0


@pytest.mark.parametrize("bad_version", [2.0, True, False, "2", None])
def test_load_manifest_rejects_non_integer_sprite_version(tmp_path: Path, bad_version: object):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": bad_version,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="spriteVersionNumber"):
        load_manifest(path)


def test_load_manifest_rejects_duplicate_variant_ids_in_same_state(tmp_path: Path):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "variants": {
                    "coding": [
                        {"id": "v2", "path": "variants/coding_a.webp", "frames": 6},
                        {"id": "v2", "path": "variants/coding_b.webp", "frames": 6},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match=r"duplicate variant id 'v2' in state 'coding'"):
        load_manifest(path)


def test_load_manifest_accepts_same_variant_id_across_different_states(tmp_path: Path):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "variants": {
                    "coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}],
                    "review": [{"id": "v2", "path": "variants/review_v2.webp", "frames": 6}],
                },
            }
        ),
        encoding="utf-8",
    )
    manifest = load_manifest(path)
    assert manifest.variants["coding"][0].id == "v2"
    assert manifest.variants["review"][0].id == "v2"


@pytest.mark.parametrize(
    "bad_path",
    [
        "spritesheet\x00.webp",
        "\x00",
        "spritesheet.webp\n",
        "\nspritesheet.webp",
        "sub\r/spritesheet.webp",
        "sub\t/spritesheet.webp",
        "sheet\x1f.webp",
        "sheet\x7f.webp",
    ],
)
def test_load_manifest_rejects_control_chars_in_spritesheet_path(tmp_path: Path, bad_path: str):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": bad_path,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="control characters"):
        load_manifest(path)


@pytest.mark.parametrize(
    "bad_path",
    [
        "variants/coding\x00.webp",
        "\x00",
        "variants/coding.webp\n",
        "variants/\tcoding.webp",
        "variants/coding\x1f.webp",
        "variants/coding\x7f.webp",
    ],
)
def test_load_manifest_rejects_control_chars_in_variant_path(tmp_path: Path, bad_path: str):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "variants": {"coding": [{"id": "v2", "path": bad_path, "frames": 6}]},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="control characters"):
        load_manifest(path)


def test_load_manifest_accepts_subdirectories_spaces_and_unicode_paths(tmp_path: Path):
    path = tmp_path / "pet.json"
    path.write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "assets/my sheet 日本語.webp",
                "variants": {
                    "coding": [
                        {"id": "v2", "path": "variants/coding v2 東京.webp", "frames": 6},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    manifest = load_manifest(path)
    assert manifest.spritesheet_path == "assets/my sheet 日本語.webp"
    assert manifest.variants["coding"][0].path == "variants/coding v2 東京.webp"


def test_load_manifest_rejects_deeply_nested_json(tmp_path: Path):
    path = tmp_path / "pet.json"
    path.write_text("[" * 10000 + "]" * 10000, encoding="utf-8")
    with pytest.raises(ManifestError, match="Invalid JSON"):
        load_manifest(path)
