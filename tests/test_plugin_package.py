import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from deskpet import cli
from deskpet.cli import main


def test_install_plugin_without_sidecar_copies_only_hooks(tmp_path: Path):
    code = main(["install-plugin", "--target", str(tmp_path), "--without-sidecar"])
    assert code == 0
    assert (tmp_path / "plugin.json").is_file()
    assert (tmp_path / "hooks.json").is_file()
    assert (tmp_path / "scripts" / "run_hook.py").is_file()
    assert not (tmp_path / "sidecars").exists()

    hooks = json.loads((tmp_path / "hooks.json").read_text(encoding="utf-8"))
    assert "deskpet" in hooks
    assert set(hooks["deskpet"].keys()) == {
        "SessionStart",
        "PreInvocation",
        "PreToolUse",
        "PostToolUse",
        "PostInvocation",
        "Stop",
    }


def test_install_plugin_with_custom_port_syncs_hooks_and_sidecar(tmp_path: Path):
    code = main(["--hook-port", "49123", "install-plugin", "--target", str(tmp_path)])
    assert code == 0
    hooks = json.loads((tmp_path / "hooks.json").read_text(encoding="utf-8"))
    assert "--port 49123" in hooks["deskpet"]["SessionStart"][0]["command"]
    sidecar_cfg = json.loads(
        (tmp_path / "sidecars" / "deskpet" / "sidecar.json").read_text(encoding="utf-8")
    )
    assert sidecar_cfg["env"]["DESKPET_PORT"] == "49123"
    assert (tmp_path / "sidecars" / "deskpet" / "server.py").is_file()


def test_default_plugin_src_dir_prefers_cwd_then_bundled(tmp_path: Path, monkeypatch):
    fake_root = tmp_path / "repo"
    fake_pkg = fake_root / "src" / "deskpet"
    fake_pkg.mkdir(parents=True)
    fake_file = fake_pkg / "cli.py"
    fake_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(cli, "__file__", str(fake_file))

    cwd_dir = tmp_path / "workdir"
    cwd_dir.mkdir()
    monkeypatch.chdir(cwd_dir)

    assert cli._default_plugin_src_dir() == fake_root / "plugin"

    bundled_plugin = fake_pkg / "_bundled" / "plugin"
    bundled_plugin.mkdir(parents=True)
    assert cli._default_plugin_src_dir() == bundled_plugin

    cwd_plugin = cwd_dir / "plugin"
    cwd_plugin.mkdir()
    assert cli._default_plugin_src_dir() == cwd_plugin


def test_install_plugin_without_sidecar_unlinks_symlinked_sidecars_in_owned_dir(tmp_path: Path):
    target = tmp_path / "deskpet"
    assert main(["install-plugin", "--target", str(target), "--without-sidecar"]) == 0

    outside = tmp_path / "outside_dir"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_text("important", encoding="utf-8")

    sidecar_link = target / "sidecars"
    try:
        os.symlink(outside, sidecar_link, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    code = main(["install-plugin", "--target", str(target), "--without-sidecar"])
    assert code == 0
    assert not sidecar_link.exists() and not sidecar_link.is_symlink()
    assert keep.read_text(encoding="utf-8") == "important"


def test_install_plugin_without_sidecar_refuses_unowned_target_with_sidecars(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    unowned = tmp_path / "unowned"
    sidecars = unowned / "sidecars"
    sidecars.mkdir(parents=True)
    marker = sidecars / "keep.txt"
    marker.write_text("do-not-delete", encoding="utf-8")

    code = main(["install-plugin", "--target", str(unowned), "--without-sidecar"])
    err = capsys.readouterr().err
    assert code == 1
    assert "plugin.json" in err.lower()
    assert marker.read_text(encoding="utf-8") == "do-not-delete"

    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "plugin.json").write_text(json.dumps({"name": "other"}), encoding="utf-8")
    outside = tmp_path / "outside_target"
    outside.mkdir()
    try:
        os.symlink(outside, foreign / "sidecars", target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    code2 = main(["install-plugin", "--target", str(foreign), "--without-sidecar"])
    assert code2 == 1
    assert (foreign / "sidecars").is_symlink()
    assert outside.is_dir()


def _all_hook_commands(hooks: dict) -> list[str]:
    commands: list[str] = []
    for entries in hooks.get("deskpet", {}).values():
        for entry in entries:
            if "command" in entry:
                commands.append(entry["command"])
            for nested in entry.get("hooks", []):
                if "command" in nested:
                    commands.append(nested["command"])
    return commands


def test_format_hook_command_posix_escapes_special_characters(monkeypatch):
    monkeypatch.setattr(cli, "_is_windows", lambda: False)
    python_exe = '/opt/my "py" $HOME/bin/python3'
    script_path = Path('/tmp/my "quoted" $USER_DIR/plugin/scripts/run_hook.py')  # noqa: S108

    cmd = cli._format_hook_command(python_exe, script_path, 49123)
    assert shlex.split(cmd) == [python_exe, str(script_path), "--port", "49123"]


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows filesystems disallow double quotes in directory names",
)
def test_install_plugin_posix_escapes_spaces_quotes_and_dollar(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cli, "_is_windows", lambda: False)
    fake_python = str(tmp_path / 'bin "py" $PY/python3')
    monkeypatch.setattr(cli.sys, "executable", fake_python)
    target = tmp_path / 'my "quoted" $USER_DIR' / "plugin"

    code = main(
        ["--hook-port", "49123", "install-plugin", "--target", str(target), "--without-sidecar"]
    )
    assert code == 0

    hooks = json.loads((target / "hooks.json").read_text(encoding="utf-8"))
    commands = _all_hook_commands(hooks)
    assert commands
    expected = [fake_python, str(target / "scripts" / "run_hook.py"), "--port", "49123"]
    for cmd in commands:
        assert shlex.split(cmd) == expected


def test_install_plugin_windows_quotes_paths_with_spaces(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cli, "_is_windows", lambda: True)
    fake_python = str(tmp_path / "Program Files (x86)" / "Python 3.12" / "python.exe")
    monkeypatch.setattr(cli.sys, "executable", fake_python)
    target = tmp_path / "My Plugins" / "deskpet plugin"

    code = main(
        ["--hook-port", "49123", "install-plugin", "--target", str(target), "--without-sidecar"]
    )
    assert code == 0

    hooks = json.loads((target / "hooks.json").read_text(encoding="utf-8"))
    expected = subprocess.list2cmdline(
        [fake_python, str(target / "scripts" / "run_hook.py"), "--port", "49123"]
    )
    commands = _all_hook_commands(hooks)
    assert commands
    for cmd in commands:
        assert cmd == expected
        assert f'"{fake_python}"' in cmd
        assert f'"{target / "scripts" / "run_hook.py"}"' in cmd


@pytest.mark.parametrize(
    "bad_segment",
    [
        "bad&calc",
        "bad|pipe",
        "bad%TEMP%",
        "bad!VAR!",
        "bad^caret",
        "bad<in",
        "bad>out",
        'bad"quote',
        "bad;semi",
        "bad`tick",
        "bad\nnewline",
    ],
)
def test_install_plugin_windows_rejects_unsafe_target_path(
    tmp_path: Path, monkeypatch, capsys, bad_segment: str
):
    monkeypatch.setattr(cli, "_is_windows", lambda: True)
    monkeypatch.setattr(cli.sys, "executable", r"C:\Python312\python.exe")
    target = tmp_path / bad_segment / "plugin"

    code = main(["install-plugin", "--target", str(target), "--without-sidecar"])
    err = capsys.readouterr().err
    assert code != 0
    assert "error:" in err.lower()
    assert "windows" in err.lower()
    assert not (target / "hooks.json").exists()


def test_install_plugin_windows_rejects_unsafe_python_executable(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.setattr(cli, "_is_windows", lambda: True)
    monkeypatch.setattr(cli.sys, "executable", r"C:\bad&dir\python.exe")
    target = tmp_path / "safe_plugin"

    code = main(["install-plugin", "--target", str(target), "--without-sidecar"])
    err = capsys.readouterr().err
    assert code != 0
    assert "python executable" in err.lower()
    assert not (target / "hooks.json").exists()
