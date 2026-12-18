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


def test_cli_uninstall_plugin_removes_owned_dir_and_prints_next_step(
    tmp_path: Path, monkeypatch, capsys
):
    target = tmp_path / "plugins" / "deskpet"
    target.mkdir(parents=True)
    (target / "plugin.json").write_text(json.dumps({"name": "deskpet"}), encoding="utf-8")
    (target / "hooks.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("deskpet.uninstall.post_bridge", lambda *_a, **_kw: False)
    monkeypatch.setenv("DESKPET_DATA_DIR", str(tmp_path / ".deskpet"))

    code = main(["uninstall-plugin", "--target", str(target)])
    out = capsys.readouterr().out
    assert code == 0
    assert not target.exists()
    assert "uv tool uninstall deskpet" in out


def test_cli_uninstall_plugin_refuses_foreign_target(tmp_path: Path, capsys):
    target = tmp_path / "plugins" / "other"
    target.mkdir(parents=True)
    (target / "plugin.json").write_text(json.dumps({"name": "other"}), encoding="utf-8")

    code = main(["uninstall-plugin", "--target", str(target)])
    err = capsys.readouterr().err
    assert code == 1
    assert target.exists()
    assert "deskpet" in err.lower()


def test_cli_uninstall_plugin_reports_locked_sidecar_exit_2(tmp_path: Path, monkeypatch, capsys):
    from deskpet.uninstall import UninstallReport

    target = tmp_path / "plugins" / "deskpet"
    locked = target / "sidecars" / "deskpet"
    monkeypatch.setattr(
        cli,
        "uninstall_plugin",
        lambda *_a, **_kw: UninstallReport(
            target=target,
            removed=[target / "hooks.json"],
            skipped=[(locked, "PermissionError")],
        ),
    )

    code = main(["uninstall-plugin", "--target", str(target)])
    err = capsys.readouterr().err
    assert code == 2
    assert "reload window" in err.lower() or "customizations" in err.lower()


def test_cli_uninstall_plugin_absent_target_exits_0(tmp_path: Path, capsys):
    missing = tmp_path / "plugins" / "deskpet"
    code = main(["uninstall-plugin", "--target", str(missing)])
    out = capsys.readouterr().out
    assert code == 0
    assert "already removed" in out.lower()


@pytest.mark.parametrize(
    ("extra_args", "expected_method"),
    [
        ([], 0),
        (["--webp-method", "4"], 4),
    ],
)
def test_cli_convert_forwards_webp_method(
    tmp_path: Path, monkeypatch, capsys, extra_args: list[str], expected_method: int
):
    import deskpet.spritesheet as spritesheet_mod

    src = tmp_path / "sheet.png"
    out_dir = tmp_path / "out"
    captured: dict = {}

    def fake_convert_sheet(input_path, target_dir, **kwargs):
        captured["input_path"] = input_path
        captured["out_dir"] = target_dir
        captured.update(kwargs)
        return [target_dir / "spritesheet.webp"]

    monkeypatch.setattr(spritesheet_mod, "convert_sheet", fake_convert_sheet)

    code = main(["convert", str(src), "-o", str(out_dir), *extra_args])
    assert code == 0
    assert captured["input_path"] == src
    assert captured["out_dir"] == out_dir
    assert captured["webp_method"] == expected_method
    assert "spritesheet.webp" in capsys.readouterr().out


@pytest.mark.parametrize("bad_value", ["-1", "7"])
def test_cli_convert_rejects_invalid_webp_method(tmp_path: Path, bad_value: str):
    src = tmp_path / "sheet.png"
    with pytest.raises(SystemExit) as exc:
        main(["convert", str(src), "--webp-method", bad_value])
    assert exc.value.code != 0
