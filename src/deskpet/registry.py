"""Discovery and boundary validation for data-driven pet packs."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from deskpet.models import (
    ATLAS_HEIGHT,
    ATLAS_WIDTH,
    CELL_HEIGHT,
    CELL_WIDTH,
    ManifestError,
    PetPack,
    load_manifest,
)

ALLOWED_PACK_FORMATS: tuple[str, ...] = ("WEBP",)
MAX_PACK_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MiB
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


def default_pets_dir() -> Path:
    """Resolve the pet packs directory from DESKPET_PETS_DIR or local checkout."""
    env_dir = os.environ.get("DESKPET_PETS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    cwd_pets = Path.cwd() / "pets"
    if cwd_pets.is_dir():
        return cwd_pets
    bundled_pets = Path(__file__).resolve().parent / "_bundled" / "pets"
    if bundled_pets.is_dir():
        return bundled_pets
    return Path(__file__).resolve().parents[2] / "pets"


def discover_pets(pets_dir: Path) -> dict[str, PetPack]:
    """Scan pets_dir/*/pet.json and return packs keyed and sorted by pet id."""
    if not pets_dir.is_dir():
        return {}

    discovered: dict[str, PetPack] = {}
    for entry in sorted(pets_dir.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir():
            continue
        manifest_path = entry / "pet.json"
        if not manifest_path.is_file():
            continue
        manifest = load_manifest(manifest_path)
        if manifest.id in discovered:
            raise ManifestError(
                f"Duplicate pet id '{manifest.id}' in {manifest_path} "
                f"(already defined in {discovered[manifest.id].root_dir})"
            )
        sprite_file = (entry / manifest.spritesheet_path).resolve()
        discovered[manifest.id] = PetPack(
            manifest=manifest,
            root_dir=entry.resolve(),
            spritesheet_file=sprite_file,
        )

    return dict(sorted(discovered.items(), key=lambda item: item[0].lower()))


def validate_pack(pack: PetPack, *, check_dimensions: bool = True) -> list[str]:
    """Return human-readable validation errors for a pet pack, or [] when valid."""
    errors: list[str] = []
    root = pack.root_dir.resolve()
    sprite = pack.spritesheet_file.resolve()

    if not sprite.is_relative_to(root):
        errors.append(
            f"{pack.manifest.id}: spritesheetPath '{pack.manifest.spritesheet_path}' "
            f"escapes outside pet directory {root}"
        )
        return errors

    if not sprite.is_file():
        errors.append(f"{pack.manifest.id}: missing spritesheet file {sprite}")
        return errors

    sprite_bytes = sprite.stat().st_size
    if sprite_bytes == 0:
        errors.append(f"{pack.manifest.id}: empty spritesheet file {sprite}")
        return errors
    if sprite_bytes > MAX_PACK_IMAGE_BYTES:
        errors.append(
            f"{pack.manifest.id}: spritesheet file exceeds maximum size "
            f"({sprite_bytes} > {MAX_PACK_IMAGE_BYTES} bytes)"
        )
        return errors

    if check_dimensions:
        try:
            from PIL import Image
        except ImportError:
            errors.append(
                f"{pack.manifest.id}: Pillow is required for dimension checks "
                "(install with `deskpet[tools]`)"
            )
            return errors

        try:
            with (
                _bounded_image_pixels(Image, MAX_PACK_IMAGE_PIXELS),
                Image.open(sprite, formats=list(ALLOWED_PACK_FORMATS)) as img,
            ):
                size = img.size
        except (OSError, Image.DecompressionBombError) as exc:
            errors.append(f"{pack.manifest.id}: unreadable spritesheet ({exc})")
            return errors

        if size != (ATLAS_WIDTH, ATLAS_HEIGHT):
            errors.append(
                f"{pack.manifest.id}: expected {ATLAS_WIDTH}x{ATLAS_HEIGHT} atlas, "
                f"got {size[0]}x{size[1]}"
            )

    for state_key, variants in pack.manifest.variants.items():
        for var in variants:
            vfile = (root / var.path).resolve()
            if not vfile.is_relative_to(root):
                errors.append(
                    f"{pack.manifest.id}: variant {state_key}/{var.id} path '{var.path}' "
                    f"escapes outside pet directory {root}"
                )
                continue
            if not vfile.is_file():
                errors.append(
                    f"{pack.manifest.id}: missing or empty variant {state_key}/{var.id} at {vfile}"
                )
                continue
            vfile_bytes = vfile.stat().st_size
            if vfile_bytes == 0:
                errors.append(
                    f"{pack.manifest.id}: missing or empty variant {state_key}/{var.id} at {vfile}"
                )
                continue
            if vfile_bytes > MAX_PACK_IMAGE_BYTES:
                errors.append(
                    f"{pack.manifest.id}: variant {state_key}/{var.id} exceeds maximum file size "
                    f"({vfile_bytes} > {MAX_PACK_IMAGE_BYTES} bytes)"
                )
                continue
            if check_dimensions:
                try:
                    from PIL import Image

                    with (
                        _bounded_image_pixels(Image, MAX_PACK_IMAGE_PIXELS),
                        Image.open(vfile, formats=list(ALLOWED_PACK_FORMATS)) as vimg,
                    ):
                        vsize = vimg.size
                except (OSError, Image.DecompressionBombError) as exc:
                    errors.append(
                        f"{pack.manifest.id}: unreadable variant {state_key}/{var.id} ({exc})"
                    )
                    continue
                expected_size = (var.frames * CELL_WIDTH, CELL_HEIGHT)
                if vsize != expected_size:
                    errors.append(
                        f"{pack.manifest.id}: variant {state_key}/{var.id} expected "
                        f"{expected_size[0]}x{expected_size[1]}, got {vsize[0]}x{vsize[1]}"
                    )

    return errors
