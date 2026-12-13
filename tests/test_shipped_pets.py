from pathlib import Path

from deskpet.registry import discover_pets, validate_pack

REPO_PETS = Path(__file__).resolve().parents[1] / "pets"


def test_all_shipped_pets_are_valid():
    packs = discover_pets(REPO_PETS)
    assert {"ryu-chan", "aqua-maid", "amber", "kitsune", "femme_soule"}.issubset(packs.keys())
    for pet_id, pack in packs.items():
        errors = validate_pack(pack, check_dimensions=True)
        assert errors == [], f"{pet_id} failed validation: {errors}"
