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


def _write_valid_cli_pack(root: Path, pet_id: str) -> Path:
    pet_dir = root / pet_id
    pet_dir.mkdir(parents=True)
    (pet_dir / "pet.json").write_text(
        json.dumps(
            {
                "id": pet_id,
                "displayName": pet_id.title(),
                "description": f"{pet_id} description",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(pet_dir / "spritesheet.webp", format="WEBP")
    return pet_dir


def test_cli_list_survives_corrupt_sibling_pack(tmp_path: Path, capsys):
    _write_valid_cli_pack(tmp_path, "healthy")
    bad = tmp_path / "corrupt"
    bad.mkdir()
    (bad / "pet.json").write_text("{bad json", encoding="utf-8")

    code = main(["--pets-dir", str(tmp_path), "list"])
    captured = capsys.readouterr()
    assert code == 0
    assert "healthy\tHealthy\thealthy description" in captured.out
    assert "warning:" in captured.err.lower()
    assert "corrupt" in captured.err


def test_cli_validate_reports_discovery_and_asset_errors_together(tmp_path: Path, capsys):
    _write_valid_cli_pack(tmp_path, "healthy")

    # Broken manifest pack (non-UTF-8)
    bad_manifest = tmp_path / "bad_utf8"
    bad_manifest.mkdir()
    (bad_manifest / "pet.json").write_bytes(b"\xff\xfe\x00")

    # Valid manifest but missing spritesheet
    bad_asset = tmp_path / "missing_asset"
    bad_asset.mkdir()
    (bad_asset / "pet.json").write_text(
        json.dumps(
            {
                "id": "missing_asset",
                "displayName": "Missing Asset",
                "description": "No sprite",
                "spriteVersionNumber": 2,
                "spritesheetPath": "missing.webp",
            }
        ),
        encoding="utf-8",
    )

    code = main(["--pets-dir", str(tmp_path), "validate"])
    captured = capsys.readouterr()
    assert code == 1
    assert "OK: healthy (Healthy)" in captured.out
    assert "ERROR:" in captured.err
    assert "bad_utf8" in captured.err
    assert "missing spritesheet" in captured.err.lower()


def test_cli_launch_starts_valid_pack_when_sibling_manifest_broken(
    tmp_path: Path, monkeypatch, capsys
):
    import types

    _write_valid_cli_pack(tmp_path, "healthy")
    bad = tmp_path / "corrupt"
    bad.mkdir()
    (bad / "pet.json").write_text("{bad json", encoding="utf-8")

    launched: list[tuple[list[str], str]] = []

    def fake_run_app(valid_packs, selected, **_kwargs):
        launched.append((list(valid_packs.keys()), selected))
        return 0

    monkeypatch.setitem(sys.modules, "deskpet.ui", types.SimpleNamespace(run_app=fake_run_app))
    code = main(["--pets-dir", str(tmp_path)])
    captured = capsys.readouterr()
    assert code == 0
    assert launched == [(["healthy"], "healthy")]
    assert "warning:" in captured.err.lower()
    assert "corrupt" in captured.err


def test_cli_all_broken_packs_exit_1_for_list_validate_and_launch(
    tmp_path: Path, monkeypatch, capsys
):
    import types

    bad = tmp_path / "corrupt"
    bad.mkdir()
    (bad / "pet.json").write_text("{bad json", encoding="utf-8")

    code_list = main(["--pets-dir", str(tmp_path), "list"])
    err_list = capsys.readouterr().err
    assert code_list == 1
    assert "Error:" in err_list
    assert "corrupt" in err_list

    code_val = main(["--pets-dir", str(tmp_path), "validate"])
    err_val = capsys.readouterr().err
    assert code_val == 1
    assert "ERROR:" in err_val
    assert "corrupt" in err_val

    called = False

    def fake_run_app(*_args, **_kwargs):
        nonlocal called
        called = True
        return 0

    monkeypatch.setitem(sys.modules, "deskpet.ui", types.SimpleNamespace(run_app=fake_run_app))
    code_launch = main(["--pets-dir", str(tmp_path)])
    err_launch = capsys.readouterr().err
    assert code_launch == 1
    assert not called
    assert "Error:" in err_launch
    assert "corrupt" in err_launch
