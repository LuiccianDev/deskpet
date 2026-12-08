"""Domain models, sprite atlas geometry, and pet manifest parsing."""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

CELL_WIDTH = 192
CELL_HEIGHT = 208
GRID_COLS = 8
GRID_ROWS = 11
ATLAS_WIDTH = CELL_WIDTH * GRID_COLS
ATLAS_HEIGHT = CELL_HEIGHT * GRID_ROWS
SUPPORTED_SPRITE_VERSION = 2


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
class PetManifest:
    """Parsed metadata from a pet pack's pet.json file."""

    id: str
    display_name: str
    description: str
    sprite_version_number: int
    spritesheet_path: str
    author: str = ""


@dataclass(frozen=True)
class PetPack:
    """Resolved pet pack with validated manifest and filesystem paths."""

    manifest: PetManifest
    root_dir: Path
    spritesheet_file: Path


def _require_non_empty_str(raw: dict, key: str, path: Path) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{path}: missing or invalid '{key}'")
    return value.strip()


def load_manifest(manifest_path: Path) -> PetManifest:
    """Load and validate a pet.json manifest at the boundary."""
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"{manifest_path}: Invalid JSON ({exc})") from exc

    if not isinstance(raw, dict):
        raise ManifestError(f"{manifest_path}: manifest must be a JSON object")

    pet_id = _require_non_empty_str(raw, "id", manifest_path)
    display_name = _require_non_empty_str(raw, "displayName", manifest_path)
    spritesheet_path = _require_non_empty_str(raw, "spritesheetPath", manifest_path)

    version = raw.get("spriteVersionNumber")
    if version != SUPPORTED_SPRITE_VERSION:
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

    return PetManifest(
        id=pet_id,
        display_name=display_name,
        description=description.strip(),
        sprite_version_number=version,
        spritesheet_path=spritesheet_path,
        author=author.strip(),
    )
