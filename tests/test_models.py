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
