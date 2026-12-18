import json
from pathlib import Path

import pytest
from PIL import Image

from deskpet import registry
from deskpet.models import ManifestError, PetManifest, PetPack
from deskpet.registry import default_pets_dir, discover_pets, validate_pack


def _write_pack(root: Path, pet_id: str, size: tuple[int, int] = (1536, 2288)) -> Path:
    pet_dir = root / pet_id
    pet_dir.mkdir(parents=True)
    (pet_dir / "pet.json").write_text(
        json.dumps(
            {
                "id": pet_id,
                "displayName": pet_id.title(),
                "description": "Test pet",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", size, (0, 0, 0, 0)).save(pet_dir / "spritesheet.webp", format="WEBP")
    return pet_dir


def test_discover_pets_returns_sorted_packs(tmp_path: Path):
    _write_pack(tmp_path, "kitsune")
    _write_pack(tmp_path, "amber")
    packs = discover_pets(tmp_path)
    assert list(packs.keys()) == ["amber", "kitsune"]
    assert packs["amber"].spritesheet_file.is_file()


def test_discover_pets_raises_on_duplicate_id(tmp_path: Path):
    _write_pack(tmp_path, "alpha")
    dup = _write_pack(tmp_path, "beta")
    data = json.loads((dup / "pet.json").read_text(encoding="utf-8"))
    data["id"] = "alpha"
    (dup / "pet.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ManifestError, match="Duplicate pet id"):
        discover_pets(tmp_path)


def test_validate_pack_rejects_path_traversal(tmp_path: Path):
    pet_dir = tmp_path / "evil"
    pet_dir.mkdir()
    manifest = PetManifest("evil", "Evil", "bad", 2, "../outside.webp")
    pack = PetPack(manifest, pet_dir, (pet_dir / "../outside.webp").resolve())
    errors = validate_pack(pack, check_dimensions=False)
    assert any("outside" in err.lower() or "escape" in err.lower() for err in errors)


def test_validate_pack_checks_atlas_dimensions(tmp_path: Path):
    _write_pack(tmp_path, "small", size=(100, 100))
    pack = discover_pets(tmp_path)["small"]
    errors = validate_pack(pack, check_dimensions=True)
    assert any("1536x2288" in err for err in errors)


def test_default_pets_dir_prefers_cwd_then_bundled(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DESKPET_PETS_DIR", raising=False)
    fake_root = tmp_path / "repo"
    fake_pkg = fake_root / "src" / "deskpet"
    fake_pkg.mkdir(parents=True)
    fake_file = fake_pkg / "registry.py"
    fake_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(registry, "__file__", str(fake_file))

    cwd_dir = tmp_path / "workdir"
    cwd_dir.mkdir()
    monkeypatch.chdir(cwd_dir)

    assert default_pets_dir() == fake_root / "pets"

    bundled_pets = fake_pkg / "_bundled" / "pets"
    bundled_pets.mkdir(parents=True)
    assert default_pets_dir() == bundled_pets

    cwd_pets = cwd_dir / "pets"
    cwd_pets.mkdir()
    assert default_pets_dir() == cwd_pets


def test_validate_pack_rejects_variant_path_traversal(tmp_path: Path):
    pet_dir = _write_pack(tmp_path, "amber")
    data = json.loads((pet_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "../../secret.webp", "frames": 6}]}
    (pet_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")
    pack = discover_pets(tmp_path)["amber"]
    errors = validate_pack(pack, check_dimensions=False)
    assert any("escape" in err.lower() or "outside" in err.lower() for err in errors)


def test_validate_pack_checks_variant_dimensions(tmp_path: Path):
    pet_dir = _write_pack(tmp_path, "amber")
    vdir = pet_dir / "variants"
    vdir.mkdir()
    Image.new("RGBA", (100, 100), (0, 0, 0, 0)).save(vdir / "coding_v2.webp", format="WEBP")
    data = json.loads((pet_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]}
    (pet_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")
    pack = discover_pets(tmp_path)["amber"]
    errors = validate_pack(pack, check_dimensions=True)
    assert any("1152x208" in err for err in errors)


def test_validate_pack_rejects_non_webp_renamed_to_webp(tmp_path: Path):
    pet_dir = _write_pack(tmp_path, "disguised")
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(pet_dir / "spritesheet.webp", format="PNG")
    pack = discover_pets(tmp_path)["disguised"]
    errors = validate_pack(pack, check_dimensions=True)
    assert any("unreadable spritesheet" in err for err in errors)


def test_validate_pack_rejects_non_webp_variant_renamed_to_webp(tmp_path: Path):
    pet_dir = _write_pack(tmp_path, "amber")
    vdir = pet_dir / "variants"
    vdir.mkdir()
    Image.new("RGBA", (1152, 208), (0, 0, 0, 0)).save(vdir / "coding_v2.webp", format="PNG")
    data = json.loads((pet_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]}
    (pet_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")
    pack = discover_pets(tmp_path)["amber"]
    errors = validate_pack(pack, check_dimensions=True)
    assert any("unreadable variant coding/v2" in err for err in errors)


def test_validate_pack_rejects_oversized_spritesheet_and_variant(tmp_path: Path, monkeypatch):
    pet_dir = _write_pack(tmp_path, "large")
    sprite_size = (pet_dir / "spritesheet.webp").stat().st_size
    monkeypatch.setattr(registry, "MAX_PACK_IMAGE_BYTES", sprite_size - 1)
    pack = discover_pets(tmp_path)["large"]
    errors = validate_pack(pack, check_dimensions=True)
    assert any("exceeds maximum size" in err for err in errors)

    vdir = pet_dir / "variants"
    vdir.mkdir()
    variant_path = vdir / "coding_v2.webp"
    Image.new("RGBA", (1152, 208), (0, 0, 0, 0)).save(variant_path, format="WEBP")
    variant_size = variant_path.stat().st_size
    # Allow spritesheet but reject oversized variant
    (pet_dir / "spritesheet.webp").write_bytes(b"\x00" * 16)
    monkeypatch.setattr(registry, "MAX_PACK_IMAGE_BYTES", variant_size - 1)
    data = json.loads((pet_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]}
    (pet_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")
    pack = discover_pets(tmp_path)["large"]
    errors = validate_pack(pack, check_dimensions=False)
    assert any("variant coding/v2 exceeds maximum file size" in err for err in errors)


def test_validate_pack_catches_decompression_bomb_and_preserves_stricter_limit(
    tmp_path: Path, monkeypatch
):
    _write_pack(tmp_path, "bomb")
    pack = discover_pets(tmp_path)["bomb"]

    # 1536 * 2288 = 3_514_368 pixels; ceiling of 1_000_000 triggers DecompressionBombError (> 2x)
    monkeypatch.setattr(registry, "MAX_PACK_IMAGE_PIXELS", 1_000_000)
    errors = validate_pack(pack, check_dimensions=True)
    assert any("unreadable spritesheet" in err and "limit" in err.lower() for err in errors)

    # Stricter caller-configured MAX_IMAGE_PIXELS must be preserved and restored
    monkeypatch.setattr(registry, "MAX_PACK_IMAGE_PIXELS", 16_000_000)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 500_000)
    errors = validate_pack(pack, check_dimensions=True)
    assert any("unreadable spritesheet" in err and "limit" in err.lower() for err in errors)
    assert Image.MAX_IMAGE_PIXELS == 500_000


def test_validate_pack_catches_variant_decompression_bomb(tmp_path: Path, monkeypatch):
    pet_dir = _write_pack(tmp_path, "vbomb")
    vdir = pet_dir / "variants"
    vdir.mkdir()
    Image.new("RGBA", (1152, 208), (0, 0, 0, 0)).save(vdir / "coding_v2.webp", format="WEBP")
    data = json.loads((pet_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]}
    (pet_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")
    pack = discover_pets(tmp_path)["vbomb"]

    # 1152 * 208 = 239_616 pixels; ceiling of 100_000 triggers DecompressionBombError
    monkeypatch.setattr(registry, "MAX_PACK_IMAGE_PIXELS", 100_000)
    # Use a valid-size spritesheet? Actually spritesheet fails first if >200_000, so check variant
    # by testing with a small spritesheet (10x10 = 100 pixels) and 1152x208 variant.
    Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(pet_dir / "spritesheet.webp", format="WEBP")
    errors = validate_pack(pack, check_dimensions=True)
    assert any("unreadable variant coding/v2" in err and "limit" in err.lower() for err in errors)
