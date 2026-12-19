import json
import os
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


def _write_valid_pack(root: Path, pet_id: str) -> Path:
    pet_dir = root / pet_id
    pet_dir.mkdir(parents=True)
    (pet_dir / "pet.json").write_text(
        json.dumps(
            {
                "id": pet_id,
                "displayName": pet_id.title(),
                "description": f"{pet_id} pet",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(pet_dir / "spritesheet.webp", format="WEBP")
    return pet_dir


def test_cli_list_isolates_corrupt_pack_and_warns(tmp_path: Path, capsys):
    _write_valid_pack(tmp_path, "demo")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "pet.json").write_text("{corrupt", encoding="utf-8")

    code = main(["--pets-dir", str(tmp_path), "list"])
    captured = capsys.readouterr()
    assert code == 0
    assert "demo" in captured.out
    assert "warning:" in captured.err.lower()
    assert "broken" in captured.err


def test_cli_list_unreadable_pets_dir_exits_1(tmp_path: Path, monkeypatch, capsys):
    orig_iterdir = Path.iterdir

    def guarded_iterdir(self: Path):
        if self == tmp_path:
            raise PermissionError("Permission denied")
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", guarded_iterdir)

    code = main(["--pets-dir", str(tmp_path), "list"])
    err = capsys.readouterr().err
    assert code == 1
    assert "no pets" in err.lower()
    assert "permission denied" in err.lower()


def test_cli_validate_reports_corrupt_and_duplicate_discovery_errors(tmp_path: Path, capsys):
    _write_valid_pack(tmp_path, "alpha")
    dup = _write_valid_pack(tmp_path, "beta")
    data = json.loads((dup / "pet.json").read_text(encoding="utf-8"))
    data["id"] = "alpha"
    (dup / "pet.json").write_text(json.dumps(data), encoding="utf-8")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "pet.json").write_text("{corrupt", encoding="utf-8")

    code = main(["--pets-dir", str(tmp_path), "validate"])
    captured = capsys.readouterr()
    assert code == 1
    assert "OK: alpha" in captured.out
    assert "ERROR:" in captured.err
    assert "Duplicate pet id 'alpha'" in captured.err
    assert "broken" in captured.err
    assert "Warning:" not in captured.err


def test_cli_validate_all_corrupt_exits_1_with_discovery_error(tmp_path: Path, capsys):
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "pet.json").write_text("{corrupt", encoding="utf-8")

    code = main(["--pets-dir", str(tmp_path), "validate"])
    err = capsys.readouterr().err
    assert code == 1
    assert "ERROR:" in err
    assert "broken" in err


def test_cli_launch_isolates_corrupt_pack_and_launches_valid_pack(
    tmp_path: Path, monkeypatch, capsys
):
    _write_valid_pack(tmp_path, "demo")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "pet.json").write_text("{corrupt", encoding="utf-8")

    launched: dict = {}

    def fake_run_app(valid_packs, selected, **_kwargs):
        launched["packs"] = list(valid_packs.keys())
        launched["selected"] = selected
        return 0

    import types

    monkeypatch.setitem(sys.modules, "deskpet.ui", types.SimpleNamespace(run_app=fake_run_app))
    code = main(["--pets-dir", str(tmp_path)])
    err = capsys.readouterr().err
    assert code == 0
    assert launched == {"packs": ["demo"], "selected": "demo"}
    assert "warning:" in err.lower()
    assert "broken" in err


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


def test_install_plugin_persists_deskpet_data_dir_in_sidecar_env(tmp_path: Path, monkeypatch):
    custom_data_dir = tmp_path / "custom_data"
    monkeypatch.setenv("DESKPET_DATA_DIR", str(custom_data_dir))
    target_with_env = tmp_path / "plugin_with_env"
    assert main(["install-plugin", "--target", str(target_with_env)]) == 0
    sidecar_with_env = json.loads(
        (target_with_env / "sidecars" / "deskpet" / "sidecar.json").read_text(encoding="utf-8")
    )
    assert sidecar_with_env["env"]["DESKPET_DATA_DIR"] == str(custom_data_dir)

    monkeypatch.delenv("DESKPET_DATA_DIR", raising=False)
    target_without_env = tmp_path / "plugin_without_env"
    assert main(["install-plugin", "--target", str(target_without_env)]) == 0
    sidecar_without_env = json.loads(
        (target_without_env / "sidecars" / "deskpet" / "sidecar.json").read_text(encoding="utf-8")
    )
    assert "DESKPET_DATA_DIR" not in sidecar_without_env["env"]


def test_render_hook_config_and_install_plugin_reject_deeply_nested_json(tmp_path: Path, capsys):
    from deskpet.cli import _install_plugin, _render_hook_config

    nested = "[" * 10000 + "]" * 10000
    assert len(nested) == 20000

    with pytest.raises(ValueError, match="Invalid hooks.json"):
        _render_hook_config(nested, "python -S run_hook.py --port 47890")

    # Nested hooks.json during plugin installation exits 1 with concise stderr.
    bad_hooks_src = tmp_path / "plugin_bad_hooks"
    (bad_hooks_src / "scripts").mkdir(parents=True)
    (bad_hooks_src / "plugin.json").write_text('{"name": "deskpet"}', encoding="utf-8")
    (bad_hooks_src / "scripts" / "run_hook.py").write_text("print('ok')\n", encoding="utf-8")
    (bad_hooks_src / "hooks.json").write_text(nested, encoding="utf-8")

    rc_hooks = _install_plugin(
        tmp_path / "target_bad_hooks",
        include_sidecar=False,
        hook_port=47890,
        plugin_src=bad_hooks_src,
    )
    err_hooks = capsys.readouterr().err
    assert rc_hooks == 1
    assert err_hooks.startswith("Error: ")
    assert "Traceback" not in err_hooks

    # Nested sidecar.json during plugin installation exits 1 with concise stderr.
    bad_sidecar_src = tmp_path / "plugin_bad_sidecar"
    (bad_sidecar_src / "scripts").mkdir(parents=True)
    (bad_sidecar_src / "sidecars" / "deskpet").mkdir(parents=True)
    (bad_sidecar_src / "plugin.json").write_text('{"name": "deskpet"}', encoding="utf-8")
    (bad_sidecar_src / "scripts" / "run_hook.py").write_text("print('ok')\n", encoding="utf-8")
    (bad_sidecar_src / "hooks.json").write_text(
        json.dumps({"deskpet": {"Stop": [{"command": "placeholder"}]}}),
        encoding="utf-8",
    )
    (bad_sidecar_src / "sidecars" / "deskpet" / "sidecar.json").write_text(nested, encoding="utf-8")

    rc_sidecar = _install_plugin(
        tmp_path / "target_bad_sidecar",
        include_sidecar=True,
        hook_port=47890,
        plugin_src=bad_sidecar_src,
    )
    err_sidecar = capsys.readouterr().err
    assert rc_sidecar == 1
    assert err_sidecar.startswith("Error: ")
    assert "Traceback" not in err_sidecar


@pytest.mark.parametrize("with_pillow", [True, False])
def test_cli_launch_rejects_non_webp_and_wrong_dimensions_with_and_without_pillow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, with_pillow: bool
):
    import builtins
    import types

    bad_png = _write_valid_pack(tmp_path, "disguised")
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(bad_png / "spritesheet.webp", format="PNG")

    wrong_dim = _write_valid_pack(tmp_path, "small")
    Image.new("RGBA", (100, 100), (0, 0, 0, 0)).save(wrong_dim / "spritesheet.webp", format="WEBP")

    called = False

    def fake_run_app(*_args, **_kwargs):
        nonlocal called
        called = True
        return 0

    monkeypatch.setitem(sys.modules, "deskpet.ui", types.SimpleNamespace(run_app=fake_run_app))

    if not with_pillow:
        orig_import = builtins.__import__

        def block_pil(name, *args, **kwargs):
            if name == "PIL" or name.startswith("PIL."):
                raise ImportError("Pillow not installed")
            return orig_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_pil)

    code = main(["--pets-dir", str(tmp_path)])
    err = capsys.readouterr().err
    assert code == 1
    assert not called
    assert "no valid pet packs" in err.lower()
    assert "skipping invalid pet pack" in err.lower()


def test_cli_convert_rejects_symlinked_outputs_with_exit_1(tmp_path: Path, capsys):
    src = tmp_path / "sheet.png"
    Image.new("RGB", (8, 11), (255, 255, 255)).save(src, format="PNG")

    real_dir = tmp_path / "real_out"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_out"
    try:
        os.symlink(real_dir, sym_dir, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    code = main(["convert", str(src), "-o", str(sym_dir), "--bg", "white", "--no-upscale"])
    err = capsys.readouterr().err
    assert code == 1
    assert err.startswith("Error: ")
    assert "Traceback" not in err
    assert list(real_dir.iterdir()) == []

    code = main(
        ["convert", str(src), "-o", str(sym_dir / "nested"), "--bg", "white", "--no-upscale"]
    )
    err = capsys.readouterr().err
    assert code == 1
    assert err.startswith("Error: ")
    assert "Traceback" not in err
    assert not (real_dir / "nested").exists()

    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("keep-me", encoding="utf-8")
    out_dir = tmp_path / "out_with_symlink_file"
    out_dir.mkdir()
    os.symlink(sentinel, out_dir / "spritesheet.webp")

    code = main(["convert", str(src), "-o", str(out_dir), "--bg", "white", "--no-upscale"])
    err = capsys.readouterr().err
    assert code == 1
    assert err.startswith("Error: ")
    assert "Traceback" not in err
    assert sentinel.read_text(encoding="utf-8") == "keep-me"
