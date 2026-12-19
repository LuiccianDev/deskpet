"""Discovery and boundary validation for data-driven pet packs."""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from deskpet.fs_safety import is_symlink_or_junction as _is_symlink_or_junction
from deskpet.models import (
    ATLAS_HEIGHT,
    ATLAS_WIDTH,
    CELL_HEIGHT,
    CELL_WIDTH,
    MAX_SPRITE_BYTES,
    ManifestError,
    PetPack,
    has_control_chars,
    load_manifest,
)

ALLOWED_PACK_FORMATS: tuple[str, ...] = ("WEBP",)
MAX_PACK_IMAGE_PIXELS = 16_000_000


@contextlib.contextmanager
def _bounded_image_pixels(image_module: Any, max_pixels: int) -> Iterator[None]:
    """Clamp Pillow's MAX_IMAGE_PIXELS ceiling without raising a stricter caller limit."""
    previous = image_module.MAX_IMAGE_PIXELS
    image_module.MAX_IMAGE_PIXELS = max_pixels if previous is None else min(previous, max_pixels)
    try:
        yield
    finally:
        image_module.MAX_IMAGE_PIXELS = previous


def _decode_pack_image(image_module: Any, path: Path) -> tuple[tuple[int, int], str]:
    """Open, fully decode, and return (size, mode) for a WebP pack image."""
    with (
        _bounded_image_pixels(image_module, MAX_PACK_IMAGE_PIXELS),
        image_module.open(path, formats=list(ALLOWED_PACK_FORMATS)) as img,
    ):
        img.load()
        return img.size, img.mode


def _has_symlink_component(root: Path, rel_path: Path) -> bool:
    current = root
    for part in rel_path.parts:
        current = current / part
        if part not in (".", "..") and _is_symlink_or_junction(current):
            return True
    return False


def _validate_asset_file(
    pet_id: str,
    root: Path,
    rel_path_str: str,
    label: str,
) -> tuple[Path | None, str | None]:
    if has_control_chars(rel_path_str):
        return (
            None,
            f"{pet_id}: {label} path {rel_path_str!r} must not contain control characters",
        )

    rel_path = Path(rel_path_str)
    if rel_path.is_absolute():
        return (
            None,
            f"{pet_id}: {label} path '{rel_path_str}' escapes outside pet directory {root}",
        )

    if _has_symlink_component(root, rel_path):
        return (
            None,
            f"{pet_id}: {label} path '{rel_path_str}' must not use symlinks",
        )

    candidate = root / rel_path
    try:
        resolved = candidate.resolve()
    except (OSError, ValueError) as exc:
        return None, f"{pet_id}: invalid {label} path {rel_path_str!r} ({exc})"

    if not resolved.is_relative_to(root):
        return (
            None,
            f"{pet_id}: {label} path '{rel_path_str}' escapes outside pet directory {root}",
        )

    try:
        st = candidate.lstat()
    except (OSError, ValueError):
        return None, f"{pet_id}: missing {label} file {resolved}"

    if not stat.S_ISREG(st.st_mode):
        return None, f"{pet_id}: {label} file {resolved} must be a regular file"

    if st.st_size == 0:
        return None, f"{pet_id}: empty {label} file {resolved}"

    if st.st_size > MAX_SPRITE_BYTES:
        return (
            None,
            f"{pet_id}: {label} file {resolved} exceeds {MAX_SPRITE_BYTES} byte limit "
            f"({st.st_size} bytes)",
        )

    return resolved, None


def default_pets_dir() -> Path:
    """Resolve the pet packs directory from DESKPET_PETS_DIR, bundled assets, or checkout."""
    env_dir = os.environ.get("DESKPET_PETS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    bundled_pets = Path(__file__).resolve().parent / "_bundled" / "pets"
    if bundled_pets.is_dir():
        return bundled_pets
    return Path(__file__).resolve().parents[2] / "pets"


def discover_pets_with_errors(pets_dir: Path) -> tuple[dict[str, PetPack], list[str]]:
    """Scan pets_dir/*/pet.json, isolating per-pack errors and returning (packs, errors)."""
    try:
        if not pets_dir.is_dir():
            return {}, []
        resolved_pets_dir = pets_dir.resolve()
        entries = sorted(pets_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        return {}, [f"Failed to scan pets directory {pets_dir}: {exc}"]

    discovered: dict[str, PetPack] = {}
    errors: list[str] = []
    for entry in entries:
        try:
            if _is_symlink_or_junction(entry) or not entry.is_dir():
                continue
            root_dir = entry.resolve()
            if not root_dir.is_relative_to(resolved_pets_dir):
                continue
            manifest_path = entry / "pet.json"
            if _is_symlink_or_junction(manifest_path) or not manifest_path.is_file():
                continue
            manifest = load_manifest(manifest_path)
            if manifest.id in discovered:
                errors.append(
                    f"Duplicate pet id '{manifest.id}' in {manifest_path} "
                    f"(already defined in {discovered[manifest.id].root_dir})"
                )
                continue
            sprite_file = (root_dir / manifest.spritesheet_path).resolve()
            discovered[manifest.id] = PetPack(
                manifest=manifest,
                root_dir=root_dir,
                spritesheet_file=sprite_file,
            )
        except ManifestError as exc:
            errors.append(str(exc))
        except (OSError, ValueError) as exc:
            errors.append(f"{entry}: {exc}")

    return dict(sorted(discovered.items(), key=lambda item: item[0].lower())), errors


def discover_pets(pets_dir: Path) -> dict[str, PetPack]:
    """Scan pets_dir/*/pet.json and return packs keyed and sorted by pet id."""
    packs, errors = discover_pets_with_errors(pets_dir)
    if errors:
        raise ManifestError(errors[0])
    return packs


def validate_pack(pack: PetPack, *, check_dimensions: bool = True) -> list[str]:
    """Return human-readable validation errors for a pet pack, or [] when valid."""
    errors: list[str] = []
    if has_control_chars(str(pack.root_dir)):
        errors.append(
            f"{pack.manifest.id}: invalid pack directory {str(pack.root_dir)!r} "
            "(must not contain control characters)"
        )
        return errors

    if _is_symlink_or_junction(pack.root_dir):
        errors.append(f"{pack.manifest.id}: pack directory {pack.root_dir} must not be a symlink")
        return errors

    try:
        root = pack.root_dir.resolve()
    except (OSError, ValueError) as exc:
        errors.append(f"{pack.manifest.id}: invalid pack directory {pack.root_dir} ({exc})")
        return errors

    if has_control_chars(str(pack.spritesheet_file)):
        errors.append(
            f"{pack.manifest.id}: invalid spritesheet file {str(pack.spritesheet_file)!r} "
            "(must not contain control characters)"
        )
        return errors

    if _is_symlink_or_junction(pack.spritesheet_file):
        errors.append(
            f"{pack.manifest.id}: spritesheet file {pack.spritesheet_file} must not be a symlink"
        )
        return errors

    sprite, sprite_err = _validate_asset_file(
        pack.manifest.id,
        root,
        pack.manifest.spritesheet_path,
        "spritesheet",
    )
    if sprite_err is not None or sprite is None:
        errors.append(sprite_err or f"{pack.manifest.id}: invalid spritesheet")
        return errors

    try:
        resolved_sprite_file = pack.spritesheet_file.resolve()
    except (OSError, ValueError) as exc:
        errors.append(
            f"{pack.manifest.id}: invalid spritesheet file {pack.spritesheet_file} ({exc})"
        )
        return errors

    if not resolved_sprite_file.is_relative_to(root):
        errors.append(
            f"{pack.manifest.id}: spritesheetPath '{pack.manifest.spritesheet_path}' "
            f"escapes outside pet directory {root}"
        )
        return errors

    image_module: Any = None
    if check_dimensions:
        try:
            from PIL import Image
        except ImportError:
            errors.append(
                f"{pack.manifest.id}: Pillow is required for dimension checks "
                "(install with `deskpet[tools]`)"
            )
            return errors
        image_module = Image

        try:
            size, mode = _decode_pack_image(image_module, sprite)
        except (OSError, SyntaxError, image_module.DecompressionBombError) as exc:
            errors.append(f"{pack.manifest.id}: unreadable spritesheet ({exc})")
            return errors

        if mode != "RGBA":
            errors.append(f"{pack.manifest.id}: spritesheet must be RGBA, got {mode}")

        if size != (ATLAS_WIDTH, ATLAS_HEIGHT):
            errors.append(
                f"{pack.manifest.id}: expected {ATLAS_WIDTH}x{ATLAS_HEIGHT} atlas, "
                f"got {size[0]}x{size[1]}"
            )

    for state_key, variants in pack.manifest.variants.items():
        for var in variants:
            vfile, var_err = _validate_asset_file(
                pack.manifest.id,
                root,
                var.path,
                f"variant {state_key}/{var.id}",
            )
            if var_err is not None or vfile is None:
                errors.append(
                    var_err or f"{pack.manifest.id}: invalid variant {state_key}/{var.id}"
                )
                continue
            if image_module is not None:
                try:
                    vsize, vmode = _decode_pack_image(image_module, vfile)
                except (OSError, SyntaxError, image_module.DecompressionBombError) as exc:
                    errors.append(
                        f"{pack.manifest.id}: unreadable variant {state_key}/{var.id} ({exc})"
                    )
                    continue
                if vmode != "RGBA":
                    errors.append(
                        f"{pack.manifest.id}: variant {state_key}/{var.id} "
                        f"must be RGBA, got {vmode}"
                    )
                expected_size = (var.frames * CELL_WIDTH, CELL_HEIGHT)
                if vsize != expected_size:
                    errors.append(
                        f"{pack.manifest.id}: variant {state_key}/{var.id} expected "
                        f"{expected_size[0]}x{expected_size[1]}, got {vsize[0]}x{vsize[1]}"
                    )

    return errors
