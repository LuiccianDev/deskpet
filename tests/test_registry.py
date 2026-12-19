import json
from pathlib import Path

import pytest
from PIL import Image

from deskpet import registry
from deskpet.models import AnimationVariant, ManifestError, PetManifest, PetPack
from deskpet.registry import (
    default_pets_dir,
    discover_pets,
    discover_pets_with_errors,
    validate_pack,
)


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


def test_default_pets_dir_prefers_env_then_bundled_ignoring_cwd(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DESKPET_PETS_DIR", raising=False)
    fake_root = tmp_path / "repo"
    fake_pkg = fake_root / "src" / "deskpet"
    fake_pkg.mkdir(parents=True)
    fake_file = fake_pkg / "registry.py"
    fake_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(registry, "__file__", str(fake_file))

    cwd_dir = tmp_path / "workdir"
    cwd_pets = cwd_dir / "pets"
    cwd_pets.mkdir(parents=True)
    monkeypatch.chdir(cwd_dir)

    # Without _bundled/pets or DESKPET_PETS_DIR, falls back to editable checkout (ignores CWD).
    assert default_pets_dir() == fake_root / "pets"

    # Bundled pets take precedence over editable checkout and CWD.
    bundled_pets = fake_pkg / "_bundled" / "pets"
    bundled_pets.mkdir(parents=True)
    assert default_pets_dir() == bundled_pets

    # Explicit DESKPET_PETS_DIR overrides bundled pets.
    custom_pets = tmp_path / "custom_pets"
    monkeypatch.setenv("DESKPET_PETS_DIR", str(custom_pets))
    assert default_pets_dir() == custom_pets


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


def test_discover_pets_skips_symlinked_pack_dir_and_manifest(tmp_path: Path):
    import os

    outside = tmp_path / "outside"
    outside_pack = _write_pack(outside, "external")

    pets_dir = tmp_path / "pets"
    _write_pack(pets_dir, "valid")

    linked_dir = pets_dir / "linked-dir"
    linked_manifest_pack = pets_dir / "linked-manifest"
    linked_manifest_pack.mkdir()
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(
        linked_manifest_pack / "spritesheet.webp", format="WEBP"
    )
    try:
        os.symlink(outside_pack, linked_dir, target_is_directory=True)
        os.symlink(outside_pack / "pet.json", linked_manifest_pack / "pet.json")
    except OSError:
        pytest.skip("symlinks not permitted on this platform")

    packs = discover_pets(pets_dir)
    assert list(packs.keys()) == ["valid"]


def test_validate_pack_rejects_symlinked_spritesheet_and_variant(tmp_path: Path):
    import os

    outside = tmp_path / "outside.webp"
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(outside, format="WEBP")

    pets_dir = tmp_path / "pets"
    pack_dir = _write_pack(pets_dir, "sym-sprite")
    (pack_dir / "spritesheet.webp").unlink()
    try:
        os.symlink(outside, pack_dir / "spritesheet.webp")
    except OSError:
        pytest.skip("symlinks not permitted on this platform")

    pack = discover_pets(pets_dir)["sym-sprite"]
    errors = validate_pack(pack, check_dimensions=False)
    assert any("symlink" in err.lower() for err in errors)

    var_pack_dir = _write_pack(pets_dir, "sym-var")
    vdir = var_pack_dir / "variants"
    vdir.mkdir()
    outside_var = tmp_path / "outside_var.webp"
    Image.new("RGBA", (1152, 208), (0, 0, 0, 0)).save(outside_var, format="WEBP")
    os.symlink(outside_var, vdir / "coding_v2.webp")
    data = json.loads((var_pack_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]}
    (var_pack_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")

    var_pack = discover_pets(pets_dir)["sym-var"]
    var_errors = validate_pack(var_pack, check_dimensions=False)
    assert any("symlink" in err.lower() for err in var_errors)


def test_validate_pack_rejects_symlinked_internal_file_and_oversized_assets(tmp_path: Path):
    import os

    from deskpet.models import MAX_SPRITE_BYTES

    pets_dir = tmp_path / "pets"
    internal_dir = _write_pack(pets_dir, "internal-sym")
    real_sheet = internal_dir / "real.webp"
    (internal_dir / "spritesheet.webp").rename(real_sheet)
    try:
        os.symlink(real_sheet, internal_dir / "spritesheet.webp")
    except OSError:
        pytest.skip("symlinks not permitted on this platform")

    internal_pack = discover_pets(pets_dir)["internal-sym"]
    internal_errors = validate_pack(internal_pack, check_dimensions=False)
    assert any("symlink" in err.lower() for err in internal_errors)

    big_dir = _write_pack(pets_dir, "oversized")
    with (big_dir / "spritesheet.webp").open("wb") as fh:
        fh.truncate(MAX_SPRITE_BYTES + 1)
    big_pack = discover_pets(pets_dir)["oversized"]
    big_errors = validate_pack(big_pack, check_dimensions=False)
    assert any("byte limit" in err.lower() for err in big_errors)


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


def _corrupt_webp_payload(path: Path) -> None:
    raw = bytearray(path.read_bytes())
    # Preserve the RIFF/WEBP header so lazy Image.open() reads size/mode,
    # while corrupting the compressed pixel payload so img.load() fails.
    assert len(raw) > 48
    raw[40:] = b"\xff" * (len(raw) - 40)
    path.write_bytes(bytes(raw))


def test_validate_pack_rejects_opaque_rgb_atlas_and_continues_variant_checks(tmp_path: Path):
    pet_dir = _write_pack(tmp_path, "opaque")
    Image.new("RGB", (1536, 2288), (255, 0, 0)).save(pet_dir / "spritesheet.webp", format="WEBP")
    vdir = pet_dir / "variants"
    vdir.mkdir()
    Image.new("RGBA", (100, 100), (0, 0, 0, 0)).save(vdir / "coding_v2.webp", format="WEBP")
    data = json.loads((pet_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]}
    (pet_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")

    pack = discover_pets(tmp_path)["opaque"]
    errors = validate_pack(pack, check_dimensions=True)
    assert any(
        "opaque" in err and "spritesheet" in err and "RGBA" in err and "RGB" in err
        for err in errors
    )
    assert any("variant coding/v2" in err and "1152x208" in err for err in errors)


def test_validate_pack_rejects_opaque_rgb_variant(tmp_path: Path):
    pet_dir = _write_pack(tmp_path, "amber")
    vdir = pet_dir / "variants"
    vdir.mkdir()
    Image.new("RGB", (1152, 208), (0, 255, 0)).save(vdir / "coding_v2.webp", format="WEBP")
    data = json.loads((pet_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]}
    (pet_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")

    pack = discover_pets(tmp_path)["amber"]
    errors = validate_pack(pack, check_dimensions=True)
    assert any(
        "amber" in err and "variant coding/v2" in err and "RGBA" in err and "RGB" in err
        for err in errors
    )


def test_validate_pack_rejects_corrupt_payload_webp_atlas(tmp_path: Path):
    pet_dir = _write_pack(tmp_path, "corrupt-atlas")
    sprite_path = pet_dir / "spritesheet.webp"
    img = Image.effect_noise((1536, 2288), 100).convert("RGBA")
    img.putalpha(128)
    img.save(sprite_path, format="WEBP", lossless=True)
    _corrupt_webp_payload(sprite_path)

    with Image.open(sprite_path, formats=["WEBP"]) as lazy_img:
        assert lazy_img.size == (1536, 2288)
        assert lazy_img.mode == "RGBA"

    pack = discover_pets(tmp_path)["corrupt-atlas"]
    errors = validate_pack(pack, check_dimensions=True)
    assert any("unreadable spritesheet" in err for err in errors)


def test_validate_pack_rejects_corrupt_payload_webp_variant(tmp_path: Path):
    pet_dir = _write_pack(tmp_path, "corrupt-var")
    vdir = pet_dir / "variants"
    vdir.mkdir()
    variant_path = vdir / "coding_v2.webp"
    img = Image.effect_noise((1152, 208), 100).convert("RGBA")
    img.putalpha(128)
    img.save(variant_path, format="WEBP", lossless=True)
    _corrupt_webp_payload(variant_path)

    with Image.open(variant_path, formats=["WEBP"]) as lazy_img:
        assert lazy_img.size == (1152, 208)
        assert lazy_img.mode == "RGBA"

    data = json.loads((pet_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]}
    (pet_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")

    pack = discover_pets(tmp_path)["corrupt-var"]
    errors = validate_pack(pack, check_dimensions=True)
    assert any("unreadable variant coding/v2" in err for err in errors)


def test_validate_pack_rejects_oversized_spritesheet_and_variant(tmp_path: Path, monkeypatch):
    pet_dir = _write_pack(tmp_path, "large")
    sprite_size = (pet_dir / "spritesheet.webp").stat().st_size
    monkeypatch.setattr(registry, "MAX_SPRITE_BYTES", sprite_size - 1)
    pack = discover_pets(tmp_path)["large"]
    errors = validate_pack(pack, check_dimensions=True)
    assert any("byte limit" in err.lower() for err in errors)

    vdir = pet_dir / "variants"
    vdir.mkdir()
    variant_path = vdir / "coding_v2.webp"
    Image.new("RGBA", (1152, 208), (0, 0, 0, 0)).save(variant_path, format="WEBP")
    variant_size = variant_path.stat().st_size
    (pet_dir / "spritesheet.webp").write_bytes(b"\x00" * 16)
    monkeypatch.setattr(registry, "MAX_SPRITE_BYTES", variant_size - 1)
    data = json.loads((pet_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]}
    (pet_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")
    pack = discover_pets(tmp_path)["large"]
    errors = validate_pack(pack, check_dimensions=False)
    assert any("variant coding/v2" in err and "byte limit" in err.lower() for err in errors)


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
    Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(pet_dir / "spritesheet.webp", format="WEBP")
    errors = validate_pack(pack, check_dimensions=True)
    assert any("unreadable variant coding/v2" in err and "limit" in err.lower() for err in errors)


def test_discover_pets_with_errors_isolates_corrupt_manifest(tmp_path: Path):
    _write_pack(tmp_path, "amber")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "pet.json").write_text("{not json", encoding="utf-8")

    packs, errors = discover_pets_with_errors(tmp_path)
    assert list(packs.keys()) == ["amber"]
    assert len(errors) == 1
    assert "broken" in errors[0]

    with pytest.raises(ManifestError, match="broken"):
        discover_pets(tmp_path)


def test_discover_pets_with_errors_keeps_first_sorted_pack_on_duplicate_id(tmp_path: Path):
    _write_pack(tmp_path, "alpha")
    dup = _write_pack(tmp_path, "beta")
    data = json.loads((dup / "pet.json").read_text(encoding="utf-8"))
    data["id"] = "alpha"
    (dup / "pet.json").write_text(json.dumps(data), encoding="utf-8")

    packs, errors = discover_pets_with_errors(tmp_path)
    assert list(packs.keys()) == ["alpha"]
    assert packs["alpha"].root_dir == (tmp_path / "alpha").resolve()
    assert len(errors) == 1
    assert "Duplicate pet id 'alpha'" in errors[0]


def test_discover_pets_with_errors_guards_unreadable_pets_dir(tmp_path: Path, monkeypatch):
    _write_pack(tmp_path, "amber")
    orig_iterdir = Path.iterdir

    def guarded_iterdir(self: Path):
        if self == tmp_path:
            raise PermissionError("Permission denied")
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", guarded_iterdir)

    packs, errors = discover_pets_with_errors(tmp_path)
    assert packs == {}
    assert len(errors) == 1
    assert "Failed to scan pets directory" in errors[0]

    with pytest.raises(ManifestError, match="Failed to scan pets directory"):
        discover_pets(tmp_path)


def test_discover_pets_with_errors_isolates_per_pack_oserror(tmp_path: Path, monkeypatch):
    bad_dir = _write_pack(tmp_path, "amber")
    _write_pack(tmp_path, "kitsune")
    orig_resolve = Path.resolve

    def guarded_resolve(self: Path, strict: bool = False):
        if self == bad_dir:
            raise PermissionError("Cannot resolve amber")
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", guarded_resolve)

    packs, errors = discover_pets_with_errors(tmp_path)
    assert list(packs.keys()) == ["kitsune"]
    assert len(errors) == 1
    assert "amber" in errors[0]


@pytest.mark.parametrize(
    ("manifest_override", "expected_field"),
    [
        ({"spritesheetPath": "spritesheet\x00.webp"}, "spritesheetPath"),
        (
            {"variants": {"coding": [{"id": "v2", "path": "variants/bad\x00.webp", "frames": 6}]}},
            "path",
        ),
        ({"spritesheetPath": "spritesheet\n.webp"}, "spritesheetPath"),
    ],
)
def test_discover_pets_with_errors_isolates_manifest_control_chars(
    tmp_path: Path, manifest_override: dict, expected_field: str
):
    _write_pack(tmp_path, "kitsune")
    broken_dir = _write_pack(tmp_path, "broken")
    data = json.loads((broken_dir / "pet.json").read_text(encoding="utf-8"))
    data.update(manifest_override)
    (broken_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")

    packs, errors = discover_pets_with_errors(tmp_path)
    assert list(packs.keys()) == ["kitsune"]
    assert len(errors) == 1
    assert expected_field in errors[0]
    assert "control characters" in errors[0]
    assert errors[0].startswith(str(broken_dir / "pet.json"))

    with pytest.raises(ManifestError, match="control characters"):
        discover_pets(tmp_path)


def test_discover_pets_with_errors_isolates_per_pack_value_error(tmp_path: Path, monkeypatch):
    bad_dir = _write_pack(tmp_path, "amber")
    _write_pack(tmp_path, "kitsune")
    target_sprite = bad_dir.resolve() / "spritesheet.webp"
    orig_resolve = Path.resolve

    def guarded_resolve(self: Path, strict: bool = False):
        if self == target_sprite:
            raise ValueError("lstat: embedded null character in path")
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", guarded_resolve)

    packs, errors = discover_pets_with_errors(tmp_path)
    assert list(packs.keys()) == ["kitsune"]
    assert len(errors) == 1
    assert "amber" in errors[0]
    assert "embedded null character" in errors[0]


def test_validate_pack_rejects_programmatic_nul_and_control_char_paths(tmp_path: Path):
    pet_dir = _write_pack(tmp_path, "evil")

    # Programmatic PetPack with NUL byte in spritesheet_path (valid spritesheet_file)
    nul_sprite_manifest = PetManifest("evil", "Evil", "bad", 2, "spritesheet\x00.webp")
    nul_sprite_pack = PetPack(nul_sprite_manifest, pet_dir, pet_dir / "spritesheet.webp")
    sprite_errors = validate_pack(nul_sprite_pack, check_dimensions=False)
    assert any("control characters" in err for err in sprite_errors)

    # Programmatic PetPack with valid spritesheet_path but NUL byte in spritesheet_file
    bad_file_manifest = PetManifest("evil", "Evil", "bad", 2, "spritesheet.webp")
    bad_file_pack = PetPack(bad_file_manifest, pet_dir, pet_dir / "spritesheet\x00.webp")
    file_errors = validate_pack(bad_file_pack, check_dimensions=False)
    assert any(
        "invalid spritesheet file" in err and "control characters" in err for err in file_errors
    )

    # Programmatic PetPack with NUL byte in variant path
    nul_var_manifest = PetManifest(
        "evil",
        "Evil",
        "bad",
        2,
        "spritesheet.webp",
        variants={"coding": (AnimationVariant("v2", "variants/coding\x00.webp", 6),)},
    )
    nul_var_pack = PetPack(nul_var_manifest, pet_dir, pet_dir / "spritesheet.webp")
    var_errors = validate_pack(nul_var_pack, check_dimensions=False)
    assert any("variant coding/v2" in err and "control characters" in err for err in var_errors)

    # Programmatic PetPack with NUL byte in root_dir
    bad_root = Path(f"{pet_dir}\x00")
    bad_root_pack = PetPack(bad_file_manifest, bad_root, pet_dir / "spritesheet.webp")
    root_errors = validate_pack(bad_root_pack, check_dimensions=False)
    assert any(
        "invalid pack directory" in err and "control characters" in err for err in root_errors
    )


def test_validate_pack_handles_value_error_from_resolve_and_lstat(tmp_path: Path, monkeypatch):
    _write_pack(tmp_path, "amber")
    pack = discover_pets(tmp_path)["amber"]
    target_candidate = pack.root_dir / "spritesheet.webp"

    orig_resolve = Path.resolve

    def failing_root_resolve(self: Path, strict: bool = False):
        if self == pack.root_dir:
            raise ValueError("simulated root resolve error")
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", failing_root_resolve)
    root_resolve_errors = validate_pack(pack, check_dimensions=False)
    assert any("invalid pack directory" in err for err in root_resolve_errors)
    monkeypatch.undo()

    def failing_resolve(self: Path, strict: bool = False):
        if self == target_candidate:
            raise ValueError("simulated resolve error")
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", failing_resolve)
    resolve_errors = validate_pack(pack, check_dimensions=False)
    assert any("invalid spritesheet path" in err for err in resolve_errors)
    monkeypatch.undo()

    alt_sprite = pack.root_dir / "alt.webp"
    alt_pack = PetPack(pack.manifest, pack.root_dir, alt_sprite)

    def failing_sprite_file_resolve(self: Path, strict: bool = False):
        if self == alt_sprite:
            raise ValueError("simulated spritesheet file resolve error")
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", failing_sprite_file_resolve)
    sprite_file_errors = validate_pack(alt_pack, check_dimensions=False)
    assert any("invalid spritesheet file" in err for err in sprite_file_errors)
    monkeypatch.undo()

    orig_read = registry.read_regular_file_bytes

    def failing_read(path: Path, *, max_bytes: int):
        if path == target_candidate:
            raise ValueError("simulated read error")
        return orig_read(path, max_bytes=max_bytes)

    monkeypatch.setattr(registry, "read_regular_file_bytes", failing_read)
    read_errors = validate_pack(pack, check_dimensions=False)
    assert any("invalid spritesheet path" in err for err in read_errors)


def test_validate_pack_reads_each_asset_once_without_reopening_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import io

    pet_dir = _write_pack(tmp_path, "single-read")
    vdir = pet_dir / "variants"
    vdir.mkdir()
    Image.new("RGBA", (1152, 208), (0, 0, 0, 0)).save(vdir / "coding_v2.webp", format="WEBP")
    data = json.loads((pet_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]}
    (pet_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")
    pack = discover_pets(tmp_path)["single-read"]

    read_paths: list[Path] = []
    orig_read = registry.read_regular_file_bytes

    def spy_read(path: Path, *, max_bytes: int):
        read_paths.append(path)
        return orig_read(path, max_bytes=max_bytes)

    open_inputs: list[object] = []
    orig_open = Image.open

    def spy_open(fp, *args, **kwargs):
        open_inputs.append(fp)
        return orig_open(fp, *args, **kwargs)

    monkeypatch.setattr(registry, "read_regular_file_bytes", spy_read)
    monkeypatch.setattr(Image, "open", spy_open)

    assert validate_pack(pack, check_dimensions=True) == []
    assert len(read_paths) == 2
    assert len(open_inputs) == 2
    assert all(isinstance(fp, io.BytesIO) for fp in open_inputs)


def test_validate_pack_rejects_fifo_without_blocking(tmp_path: Path):
    import os

    if not hasattr(os, "mkfifo"):
        pytest.skip("mkfifo not available on this platform")

    pet_dir = _write_pack(tmp_path, "fifo-pack")
    sprite = pet_dir / "spritesheet.webp"
    sprite.unlink()
    os.mkfifo(sprite)
    pack = discover_pets(tmp_path)["fifo-pack"]

    errors = validate_pack(pack, check_dimensions=True)
    assert any("must be a regular file" in err for err in errors)


def test_validate_pack_without_pillow_enforces_webp_format_dimensions_alpha_and_pixels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import builtins

    orig_import = builtins.__import__

    def block_pil(name, *args, **kwargs):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("Pillow not installed")
        return orig_import(name, *args, **kwargs)

    # Prepare fixtures while Pillow is still importable
    valid_dir = _write_pack(tmp_path, "valid-vp8x")
    vdir = valid_dir / "variants"
    vdir.mkdir()
    Image.new("RGBA", (1152, 208), (0, 0, 0, 0)).save(
        vdir / "coding_v2.webp", format="WEBP", lossless=True
    )
    data = json.loads((valid_dir / "pet.json").read_text(encoding="utf-8"))
    data["variants"] = {"coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]}
    (valid_dir / "pet.json").write_text(json.dumps(data), encoding="utf-8")

    png_dir = _write_pack(tmp_path, "disguised-png")
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(png_dir / "spritesheet.webp", format="PNG")

    _write_pack(tmp_path, "wrong-size", size=(100, 100))

    rgb_dir = _write_pack(tmp_path, "opaque-rgb")
    Image.new("RGB", (1536, 2288), (255, 0, 0)).save(rgb_dir / "spritesheet.webp", format="WEBP")

    packs = discover_pets(tmp_path)
    monkeypatch.setattr(builtins, "__import__", block_pil)

    # Valid VP8X atlas + VP8L variant pass without Pillow
    assert validate_pack(packs["valid-vp8x"], check_dimensions=True) == []

    # Disguised PNG rejected without Pillow
    png_errors = validate_pack(packs["disguised-png"], check_dimensions=True)
    assert any("unreadable spritesheet" in err for err in png_errors)

    # Wrong atlas dimensions rejected without Pillow
    small_errors = validate_pack(packs["wrong-size"], check_dimensions=True)
    assert any("1536x2288" in err for err in small_errors)

    # Opaque RGB (VP8 ) rejected without Pillow
    rgb_errors = validate_pack(packs["opaque-rgb"], check_dimensions=True)
    assert any("must be RGBA, got RGB" in err for err in rgb_errors)

    # Pixel ceiling enforced without Pillow
    monkeypatch.setattr(registry, "MAX_PACK_IMAGE_PIXELS", 1_000_000)
    bomb_errors = validate_pack(packs["valid-vp8x"], check_dimensions=True)
    assert any("unreadable spritesheet" in err and "limit" in err.lower() for err in bomb_errors)
