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


@pytest.mark.parametrize("tolerance", ["0", "255"])
def test_cli_convert_succeeds_with_valid_sheet_and_boundary_tolerance(
    tmp_path: Path, capsys, tolerance: str
):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (8, 11), (255, 255, 255)).save(src, format="PNG")
    out_dir = tmp_path / f"out_{tolerance}"
    code = main(
        [
            "convert",
            str(src),
            "-o",
            str(out_dir),
            "--bg",
            "white",
            "--tolerance",
            tolerance,
            "--no-upscale",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert "Generated:" in captured.out
    assert (out_dir / "spritesheet.webp").is_file()


def test_cli_convert_missing_input_exits_1_with_concise_stderr(tmp_path: Path, capsys):
    out_dir = tmp_path / "out"
    code = main(["convert", str(tmp_path / "missing.png"), "-o", str(out_dir)])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.startswith("Error: ")
    assert "Traceback" not in captured.err
    assert not out_dir.exists()


def test_cli_convert_corrupt_and_tiny_inputs_exit_1_with_concise_stderr(tmp_path: Path, capsys):
    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(b"not an image")
    out_corrupt = tmp_path / "out_corrupt"
    code = main(["convert", str(corrupt), "-o", str(out_corrupt)])
    err = capsys.readouterr().err
    assert code == 1
    assert err.startswith("Error: ")
    assert "Traceback" not in err
    assert not out_corrupt.exists()

    tiny = tmp_path / "tiny.png"
    Image.new("RGB", (4, 4), (255, 255, 255)).save(tiny, format="PNG")
    out_tiny = tmp_path / "out_tiny"
    code = main(["convert", str(tiny), "-o", str(out_tiny)])
    err = capsys.readouterr().err
    assert code == 1
    assert err.startswith("Error: ")
    assert "8x11" in err
    assert "Traceback" not in err
    assert not out_tiny.exists()


def test_cli_convert_out_dir_file_collision_exits_1(tmp_path: Path, capsys):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (8, 11), (255, 255, 255)).save(src, format="PNG")
    out_file = tmp_path / "file_collision"
    out_file.write_text("existing", encoding="utf-8")
    code = main(["convert", str(src), "-o", str(out_file)])
    err = capsys.readouterr().err
    assert code == 1
    assert err.startswith("Error: ")
    assert "Traceback" not in err


def test_cli_convert_decompression_bomb_exits_1(tmp_path: Path, monkeypatch, capsys):
    from deskpet import spritesheet

    src = tmp_path / "sheet.png"
    Image.new("RGB", (80, 110), (255, 255, 255)).save(src, format="PNG")
    out_dir = tmp_path / "out"
    monkeypatch.setattr(spritesheet, "MAX_SOURCE_IMAGE_PIXELS", 1000)

    code = main(["convert", str(src), "-o", str(out_dir)])
    err = capsys.readouterr().err
    assert code == 1
    assert err.startswith("Error: ")
    assert "Traceback" not in err
    assert not out_dir.exists()


@pytest.mark.parametrize("bad_tolerance", ["-1", "256", "abc"])
def test_cli_convert_rejects_invalid_tolerance_flag(tmp_path: Path, capsys, bad_tolerance: str):
    src = tmp_path / "sheet.png"
    with pytest.raises(SystemExit) as exc:
        main(["convert", str(src), "--tolerance", bad_tolerance])
    assert exc.value.code == 2
    assert "tolerance" in capsys.readouterr().err.lower()
