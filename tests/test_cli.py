import json
from pathlib import Path

from PIL import Image

from deskpet.cli import main


def test_cli_list_empty_dir_exits_nonzero(tmp_path: Path, capsys):
    code = main(["--pets-dir", str(tmp_path), "list"])
    assert code != 0
    assert "no pets" in capsys.readouterr().err.lower()


def test_cli_validate_passes_on_valid_pack(tmp_path: Path, capsys):
    pet_dir = tmp_path / "demo"
    pet_dir.mkdir()
    (pet_dir / "pet.json").write_text(
        json.dumps(
            {
                "id": "demo",
                "displayName": "Demo",
                "description": "Demo pet",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(pet_dir / "spritesheet.webp", format="WEBP")
    code = main(["--pets-dir", str(tmp_path), "validate"])
    assert code == 0
    assert "demo" in capsys.readouterr().out


def test_cli_validate_fails_on_invalid_pack(tmp_path: Path, capsys):
    pet_dir = tmp_path / "broken"
    pet_dir.mkdir()
    (pet_dir / "pet.json").write_text(
        json.dumps(
            {
                "id": "broken",
                "displayName": "Broken",
                "description": "Missing sprite",
                "spriteVersionNumber": 2,
                "spritesheetPath": "missing.webp",
            }
        ),
        encoding="utf-8",
    )
    code = main(["--pets-dir", str(tmp_path), "validate"])
    assert code != 0
    assert "missing spritesheet" in capsys.readouterr().err.lower()
