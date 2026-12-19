"""Domain models, sprite atlas geometry, and pet manifest parsing."""

from __future__ import annotations

import errno
import json
import os
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from deskpet.fs_safety import read_regular_file_bytes

CELL_WIDTH = 192
CELL_HEIGHT = 208
GRID_COLS = 8
GRID_ROWS = 11
ATLAS_WIDTH = CELL_WIDTH * GRID_COLS
ATLAS_HEIGHT = CELL_HEIGHT * GRID_ROWS
SUPPORTED_SPRITE_VERSION = 2
MAX_MANIFEST_BYTES = 64 * 1024
MAX_SPRITE_BYTES = 16 * 1024 * 1024
SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")


class ManifestError(ValueError):
    """Raised when a pet manifest is malformed or violates schema rules."""


class PetState(StrEnum):
    """Supported animation states mapped to atlas rows."""

    IDLE = "idle"
    RUNNING_RIGHT = "running_right"
    RUNNING_LEFT = "running_left"
    WAVING = "waving"
    JUMPING = "jumping"
    FAILED = "failed"
    WAITING = "waiting"
    CODING = "coding"
    REVIEW = "review"


@dataclass(frozen=True)
class AnimationSpec:
    """Frame timing and display metadata for one pet state."""

    state: PetState
    row: int
    label: str
    frame_times_ms: tuple[int, ...]
    default_message: str = ""


ANIMATIONS: dict[PetState, AnimationSpec] = {
    PetState.IDLE: AnimationSpec(
        state=PetState.IDLE,
        row=0,
        label="Idle",
        frame_times_ms=(250, 180, 110, 95, 110, 230),
    ),
    PetState.RUNNING_RIGHT: AnimationSpec(
        state=PetState.RUNNING_RIGHT,
        row=1,
        label="Walk right",
        frame_times_ms=(85,) * 8,
    ),
    PetState.RUNNING_LEFT: AnimationSpec(
        state=PetState.RUNNING_LEFT,
        row=2,
        label="Walk left",
        frame_times_ms=(85,) * 8,
    ),
    PetState.WAVING: AnimationSpec(
        state=PetState.WAVING,
        row=3,
        label="Waving",
        frame_times_ms=(180, 135, 150, 190),
        default_message="Hi~!",
    ),
    PetState.JUMPING: AnimationSpec(
        state=PetState.JUMPING,
        row=4,
        label="Happy",
        frame_times_ms=(240, 130, 160, 130, 240),
        default_message="Yay~!",
    ),
    PetState.FAILED: AnimationSpec(
        state=PetState.FAILED,
        row=5,
        label="Scared",
        frame_times_ms=(135, 110, 95, 105, 115, 130, 150, 210),
        default_message="Eek!",
    ),
    PetState.WAITING: AnimationSpec(
        state=PetState.WAITING,
        row=6,
        label="Resting",
        frame_times_ms=(230, 210, 175, 210, 200, 235),
        default_message="Resting...",
    ),
    PetState.CODING: AnimationSpec(
        state=PetState.CODING,
        row=7,
        label="Coding",
        frame_times_ms=(130, 115, 100, 130, 110, 165),
        default_message="Coding...",
    ),
    PetState.REVIEW: AnimationSpec(
        state=PetState.REVIEW,
        row=8,
        label="Review",
        frame_times_ms=(230, 175, 150, 140, 170, 245),
        default_message="LGTM!",
    ),
}


@dataclass(frozen=True)
class AnimationVariant:
    """Optional alternative animation strip for a PetState."""

    id: str
    path: str
    frames: int
    triggers: tuple[str, ...] = ()


@dataclass(frozen=True)
class PetManifest:
    """Parsed metadata from a pet pack's pet.json file."""

    id: str
    display_name: str
    description: str
    sprite_version_number: int
    spritesheet_path: str
    author: str = ""
    variants: dict[str, tuple[AnimationVariant, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class PetPack:
    """Resolved pet pack with validated manifest and filesystem paths."""

    manifest: PetManifest
    root_dir: Path
    spritesheet_file: Path


def has_control_chars(value: str) -> bool:
    """Return True if value contains NUL or ASCII control characters."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _require_non_empty_str(raw: dict, key: str, path: Path) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{path}: missing or invalid '{key}'")
    return value.strip()


def _require_safe_asset_path(raw: dict, key: str, path: Path) -> str:
    raw_value = raw.get(key)
    if isinstance(raw_value, str) and has_control_chars(raw_value):
        raise ManifestError(
            f"{path}: invalid '{key}' {raw_value!r} (must not contain control characters)"
        )
    return _require_non_empty_str(raw, key, path)


def _require_safe_id(raw: dict, key: str, path: Path) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or SAFE_ID_RE.fullmatch(value) is None:
        raise ManifestError(f"{path}: invalid '{key}' {value!r} (must match {SAFE_ID_RE.pattern})")
    return value


def load_manifest(manifest_path: Path) -> PetManifest:
    """Load and validate a pet.json manifest at the boundary."""
    try:
        raw_bytes, _st = read_regular_file_bytes(manifest_path, max_bytes=MAX_MANIFEST_BYTES)
    except OSError as exc:
        if exc.errno == errno.EFBIG:
            raise ManifestError(
                f"{manifest_path}: manifest exceeds {MAX_MANIFEST_BYTES} byte limit"
            ) from exc
        if exc.errno in (errno.ELOOP, errno.EINVAL, errno.EISDIR) or (
            os.name == "nt" and exc.errno == errno.EACCES and manifest_path.is_dir()
        ):
            raise ManifestError(f"{manifest_path}: manifest must be a regular file") from exc
        raise ManifestError(f"{manifest_path}: Invalid JSON ({exc})") from exc

    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ManifestError(f"{manifest_path}: Invalid JSON ({exc})") from exc

    if not isinstance(raw, dict):
        raise ManifestError(f"{manifest_path}: manifest must be a JSON object")

    pet_id = _require_safe_id(raw, "id", manifest_path)
    display_name = _require_non_empty_str(raw, "displayName", manifest_path)
    spritesheet_path = _require_safe_asset_path(raw, "spritesheetPath", manifest_path)

    version = raw.get("spriteVersionNumber")
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version != SUPPORTED_SPRITE_VERSION
    ):
        raise ManifestError(
            f"{manifest_path}: unsupported spriteVersionNumber {version!r} "
            f"(expected {SUPPORTED_SPRITE_VERSION})"
        )

    description = raw.get("description", "")
    if not isinstance(description, str):
        raise ManifestError(f"{manifest_path}: 'description' must be a string")

    author = raw.get("author", "")
    if not isinstance(author, str):
        raise ManifestError(f"{manifest_path}: 'author' must be a string")

    variants = _parse_variants(raw.get("variants"), manifest_path)

    return PetManifest(
        id=pet_id,
        display_name=display_name,
        description=description.strip(),
        sprite_version_number=version,
        spritesheet_path=spritesheet_path,
        author=author.strip(),
        variants=variants,
    )


def _parse_variants(
    raw_variants: object, manifest_path: Path
) -> dict[str, tuple[AnimationVariant, ...]]:
    if raw_variants is None:
        return {}
    if not isinstance(raw_variants, dict):
        raise ManifestError(f"{manifest_path}: 'variants' must be a JSON object")

    valid_states = {s.value for s in PetState}
    parsed: dict[str, tuple[AnimationVariant, ...]] = {}
    for state_key, items in raw_variants.items():
        if state_key not in valid_states:
            raise ManifestError(f"{manifest_path}: unknown variant state '{state_key}'")
        if not isinstance(items, list):
            raise ManifestError(f"{manifest_path}: variants['{state_key}'] must be a list")
        entries: list[AnimationVariant] = []
        seen_ids: set[str] = set()
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                raise ManifestError(
                    f"{manifest_path}: variants['{state_key}'][{idx}] must be an object"
                )
            vid = _require_safe_id(item, "id", manifest_path)
            if vid in seen_ids:
                raise ManifestError(
                    f"{manifest_path}: duplicate variant id '{vid}' in state '{state_key}'"
                )
            seen_ids.add(vid)
            vpath = _require_safe_asset_path(item, "path", manifest_path)
            frames = item.get("frames")
            if (
                not isinstance(frames, int)
                or isinstance(frames, bool)
                or not (1 <= frames <= GRID_COLS)
            ):
                raise ManifestError(
                    f"{manifest_path}: variants['{state_key}'][{idx}].frames must be 1..{GRID_COLS}"
                )
            raw_triggers = item.get("triggers", [])
            if not isinstance(raw_triggers, list) or not all(
                isinstance(t, str) and t.strip() for t in raw_triggers
            ):
                raise ManifestError(
                    f"{manifest_path}: variants['{state_key}'][{idx}].triggers "
                    "must be non-empty strings"
                )
            entries.append(
                AnimationVariant(
                    id=vid,
                    path=vpath,
                    frames=frames,
                    triggers=tuple(t.strip() for t in raw_triggers),
                )
            )
        if entries:
            parsed[state_key] = tuple(entries)
    return parsed
