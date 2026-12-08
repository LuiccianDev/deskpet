import json
import sys
from pathlib import Path

import pytest
from PIL import Image

from deskpet import cli
from deskpet.cli import gui_main, main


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


def test_gui_main_survives_none_stdio(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    with pytest.raises(SystemExit) as exc:
        gui_main(["--help"])
    assert exc.value.code == 0


def test_install_plugin_normalizes_pythonw_to_console_python(tmp_path: Path, monkeypatch):
    scripts_dir = tmp_path / "Scripts"
    scripts_dir.mkdir()
    py = scripts_dir / "python.exe"
    pyw = scripts_dir / "pythonw.exe"
    py.write_text("", encoding="utf-8")
    pyw.write_text("", encoding="utf-8")
    monkeypatch.setattr(cli, "_is_windows", lambda: True)
    monkeypatch.setattr(cli.sys, "executable", str(pyw))

    target = tmp_path / "installed_plugin"
    assert main(["install-plugin", "--target", str(target)]) == 0
    hooks = json.loads((target / "hooks.json").read_text(encoding="utf-8"))
    sidecar = json.loads((target / "sidecars" / "deskpet" / "sidecar.json").read_text("utf-8"))
    assert str(py) in hooks["deskpet"]["SessionStart"][0]["command"]
    assert sidecar["command"] == str(py)


def test_cli_launch_filters_path_traversal_pack(tmp_path: Path, monkeypatch, capsys):
    outside = tmp_path / "outside.webp"
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(outside, format="WEBP")
    pets_dir = tmp_path / "pets"
    evil = pets_dir / "evil"
    evil.mkdir(parents=True)
    (evil / "pet.json").write_text(
        json.dumps(
            {
                "id": "evil",
                "displayName": "Evil",
                "description": "escape",
                "spriteVersionNumber": 2,
                "spritesheetPath": "../../outside.webp",
            }
        ),
        encoding="utf-8",
    )
    called = False

    def fake_run_app(*_args, **_kwargs):
        nonlocal called
        called = True
        return 0

    import types

    monkeypatch.setitem(sys.modules, "deskpet.ui", types.SimpleNamespace(run_app=fake_run_app))
    code = main(["--pets-dir", str(pets_dir), "--pet", "evil"])
    assert code != 0
    assert not called
    assert "no valid pet packs" in capsys.readouterr().err.lower()
