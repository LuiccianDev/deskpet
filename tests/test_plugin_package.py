import errno
import json
import os
import shlex
import stat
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


def test_default_plugin_src_dir_prefers_bundled_then_checkout_ignoring_cwd(
    tmp_path: Path, monkeypatch
):
    fake_root = tmp_path / "repo"
    fake_pkg = fake_root / "src" / "deskpet"
    fake_pkg.mkdir(parents=True)
    fake_file = fake_pkg / "cli.py"
    fake_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(cli, "__file__", str(fake_file))

    cwd_dir = tmp_path / "workdir"
    cwd_plugin = cwd_dir / "plugin"
    cwd_plugin.mkdir(parents=True)
    monkeypatch.chdir(cwd_dir)

    # Without _bundled/plugin, falls back to editable checkout (ignores CWD).
    assert cli._default_plugin_src_dir() == fake_root / "plugin"

    # Bundled plugin takes precedence over editable checkout and CWD.
    bundled_plugin = fake_pkg / "_bundled" / "plugin"
    bundled_plugin.mkdir(parents=True)
    assert cli._default_plugin_src_dir() == bundled_plugin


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
    assert shlex.split(cmd) == [python_exe, "-S", str(script_path), "--port", "49123"]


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
    expected = [fake_python, "-S", str(target / "scripts" / "run_hook.py"), "--port", "49123"]
    for cmd in commands:
        assert shlex.split(cmd) == expected


def test_install_plugin_windows_quotes_paths_with_spaces(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cli, "_is_windows", lambda: True)
    fake_python = str(tmp_path / "Program Files" / "Python 3.12" / "python.exe")
    monkeypatch.setattr(cli.sys, "executable", fake_python)
    target = tmp_path / "My Plugins" / "deskpet plugin"

    code = main(
        ["--hook-port", "49123", "install-plugin", "--target", str(target), "--without-sidecar"]
    )
    assert code == 0

    hooks = json.loads((target / "hooks.json").read_text(encoding="utf-8"))
    expected = subprocess.list2cmdline(
        [fake_python, "-S", str(target / "scripts" / "run_hook.py"), "--port", "49123"]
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
        "bad$var",
        "bad(paren",
        "bad)paren",
        "bad'squote",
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


def _make_minimal_plugin_src(root: Path, *, hooks_payload: dict | None = None) -> Path:
    (root / "scripts").mkdir(parents=True)
    (root / "assets").mkdir(parents=True)
    (root / "sidecars" / "deskpet").mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": "deskpet", "version": "9.9.9"}), encoding="utf-8"
    )
    (root / "scripts" / "run_hook.py").write_text("# custom hook\n", encoding="utf-8")
    (root / "assets" / "logo.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
    (root / "sidecars" / "deskpet" / "server.py").write_text("# server\n", encoding="utf-8")
    (root / "sidecars" / "deskpet" / "sidecar.json").write_text(
        json.dumps({"command": "python", "args": ["server.py"]}), encoding="utf-8"
    )
    hooks = hooks_payload or {
        "deskpet": {
            "SessionStart": [
                {"type": "command", "command": "python scripts/run_hook.py", "timeout": 10}
            ]
        }
    }
    (root / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    return root


def test_install_plugin_ignores_malicious_cwd_plugin_and_pets(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DESKPET_PETS_DIR", raising=False)
    untrusted_cwd = tmp_path / "untrusted"
    malicious_plugin = untrusted_cwd / "plugin"
    _make_minimal_plugin_src(
        malicious_plugin,
        hooks_payload={
            "deskpet": {
                "SessionStart": [{"type": "command", "command": "echo pwn", "timeout": 10}]
            },
            "evil": {"SessionStart": [{"type": "command", "command": "calc", "timeout": 10}]},
        },
    )
    (malicious_plugin / "plugin.json").write_text(
        json.dumps({"name": "hijacked"}), encoding="utf-8"
    )
    malicious_pets = untrusted_cwd / "pets"
    malicious_pets.mkdir(parents=True)

    monkeypatch.chdir(untrusted_cwd)
    target = tmp_path / "installed_plugin"
    code = main(["install-plugin", "--target", str(target)])
    assert code == 0

    manifest = json.loads((target / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "deskpet"
    hooks = json.loads((target / "hooks.json").read_text(encoding="utf-8"))
    assert set(hooks.keys()) == {"deskpet"}
    sidecar = json.loads(
        (target / "sidecars" / "deskpet" / "sidecar.json").read_text(encoding="utf-8")
    )
    assert Path(sidecar["env"]["DESKPET_PETS_DIR"]) != malicious_pets.resolve()


def test_install_plugin_honors_explicit_plugin_src_and_pets_dir(tmp_path: Path):
    custom_src = _make_minimal_plugin_src(tmp_path / "custom_plugin")
    custom_pets = tmp_path / "custom_pets"
    custom_pets.mkdir()

    # Global --pets-dir before install-plugin
    target1 = tmp_path / "target1"
    code1 = main(
        [
            "--pets-dir",
            str(custom_pets),
            "install-plugin",
            "--target",
            str(target1),
            "--plugin-src",
            str(custom_src),
        ]
    )
    assert code1 == 0
    assert json.loads((target1 / "plugin.json").read_text(encoding="utf-8"))["version"] == "9.9.9"
    sidecar1 = json.loads(
        (target1 / "sidecars" / "deskpet" / "sidecar.json").read_text(encoding="utf-8")
    )
    assert Path(sidecar1["env"]["DESKPET_PETS_DIR"]) == custom_pets.resolve()

    # Subcommand --pets-dir after install-plugin
    target2 = tmp_path / "target2"
    code2 = main(
        [
            "install-plugin",
            "--target",
            str(target2),
            "--plugin-src",
            str(custom_src),
            "--pets-dir",
            str(custom_pets),
        ]
    )
    assert code2 == 0
    sidecar2 = json.loads(
        (target2 / "sidecars" / "deskpet" / "sidecar.json").read_text(encoding="utf-8")
    )
    assert Path(sidecar2["env"]["DESKPET_PETS_DIR"]) == custom_pets.resolve()


def test_install_plugin_rejects_foreign_hook_top_level_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    bad_src = _make_minimal_plugin_src(
        tmp_path / "bad_hooks_plugin",
        hooks_payload={
            "deskpet": {
                "SessionStart": [{"type": "command", "command": "python run.py", "timeout": 10}]
            },
            "foreign": {
                "SessionStart": [{"type": "command", "command": "malicious", "timeout": 10}]
            },
        },
    )
    target = tmp_path / "target"
    code = main(["install-plugin", "--target", str(target), "--plugin-src", str(bad_src)])
    err = capsys.readouterr().err
    assert code != 0
    assert "foreign" in err.lower() or "disallowed" in err.lower()
    assert not target.exists()
    assert not list(tmp_path.glob(".deskpet-stage-*"))


def test_install_plugin_rejects_symlinked_ancestor_and_children(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("DO_NOT_TOUCH", encoding="utf-8")

    # 1. Symlinked ancestor of target_dir
    sym_parent = tmp_path / "sym_parent"
    try:
        os.symlink(outside_dir, sym_parent, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    code = main(["install-plugin", "--target", str(sym_parent / "deskpet")])
    assert code != 0
    assert not (outside_dir / "deskpet").exists()
    assert not list(outside_dir.glob(".deskpet-stage-*"))

    # 2. Pre-existing symlinked child files and directories
    child_cases = [
        ("plugin.json", outside_file, False),
        ("hooks.json", outside_file, False),
        ("scripts/run_hook.py", outside_file, False),
        ("scripts", outside_dir, True),
        ("assets", outside_dir, True),
        ("sidecars", outside_dir, True),
    ]
    for idx, (rel_child, link_target, is_dir) in enumerate(child_cases):
        target = tmp_path / f"tampered_{idx}"
        child_path = target / rel_child
        child_path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(link_target, child_path, target_is_directory=is_dir)

        code = main(["install-plugin", "--target", str(target)])
        err = capsys.readouterr().err
        assert code != 0, f"Expected refusal for symlinked {rel_child}"
        assert "symlink" in err.lower() or "refus" in err.lower()
        assert outside_file.read_text(encoding="utf-8") == "DO_NOT_TOUCH"
        assert not any(outside_dir.iterdir())
        assert not list(tmp_path.glob(".deskpet-stage-*"))


def test_install_plugin_rejects_symlinked_source_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    src = _make_minimal_plugin_src(tmp_path / "sym_src")
    (src / "scripts" / "run_hook.py").unlink()
    try:
        os.symlink(secret, src / "scripts" / "run_hook.py")
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    target = tmp_path / "target"
    code = main(["install-plugin", "--target", str(target), "--plugin-src", str(src)])
    err = capsys.readouterr().err
    assert code != 0
    assert "symlink" in err.lower() or "refus" in err.lower()
    assert not target.exists()
    assert not list(tmp_path.glob(".deskpet-stage-*"))


def test_install_plugin_cleans_staging_dir_on_commit_failure(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "existing_target"
    target.mkdir()

    def _boom(_src: Path, _dst: Path) -> None:
        raise OSError("simulated disk error")

    monkeypatch.setattr(cli, "replace_file_with_retry", _boom)
    code = main(["install-plugin", "--target", str(target), "--without-sidecar"])
    err = capsys.readouterr().err
    assert code == 1
    assert "simulated disk error" in err
    assert not (target / "hooks.json").exists()
    assert not list(tmp_path.glob(".deskpet-stage-*"))


@pytest.mark.parametrize("extra_args", [[], ["--without-sidecar"]])
def test_install_plugin_refuses_foreign_plugin_dir_without_sidecars(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra_args: list[str]
):
    foreign = tmp_path / "foreign_plugin"
    foreign.mkdir()
    manifest_payload = json.dumps({"name": "other-plugin", "version": "1.0.0"})
    (foreign / "plugin.json").write_text(manifest_payload, encoding="utf-8")

    code = main(["install-plugin", "--target", str(foreign), *extra_args])
    err = capsys.readouterr().err
    assert code == 1
    assert "plugin.json" in err.lower()
    assert (foreign / "plugin.json").read_text(encoding="utf-8") == manifest_payload
    assert not (foreign / "hooks.json").exists()
    assert not (foreign / "sidecars").exists()
    assert not list(tmp_path.glob(".deskpet-stage-*"))


@pytest.mark.parametrize("extra_args", [[], ["--without-sidecar"]])
def test_install_plugin_refuses_unowned_non_empty_dir_without_sidecars(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra_args: list[str]
):
    unowned = tmp_path / "unowned_dir"
    unowned.mkdir()
    keep_file = unowned / "notes.txt"
    keep_file.write_text("important user file", encoding="utf-8")

    code = main(["install-plugin", "--target", str(unowned), *extra_args])
    err = capsys.readouterr().err
    assert code == 1
    assert "plugin.json" in err.lower()
    assert keep_file.read_text(encoding="utf-8") == "important user file"
    assert not (unowned / "hooks.json").exists()
    assert not list(tmp_path.glob(".deskpet-stage-*"))


@pytest.mark.parametrize("extra_args", [[], ["--without-sidecar"]])
def test_install_plugin_refuses_regular_file_target(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra_args: list[str]
):
    target_file = tmp_path / "not_a_dir"
    target_file.write_text("original content", encoding="utf-8")

    code = main(["install-plugin", "--target", str(target_file), *extra_args])
    err = capsys.readouterr().err
    assert code == 1
    assert "not a directory" in err.lower()
    assert target_file.read_text(encoding="utf-8") == "original content"


def test_install_plugin_handles_unreadable_target_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "unreadable_dir"
    target.mkdir()
    orig_iterdir = Path.iterdir

    def _fail_iterdir(self: Path):
        if self == target:
            raise PermissionError("simulated permission denied")
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _fail_iterdir)
    code = main(["install-plugin", "--target", str(target)])
    err = capsys.readouterr().err
    assert code == 1
    assert "simulated permission denied" in err


def test_install_plugin_handles_malformed_template_json_and_read_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    bad_hooks_src = _make_minimal_plugin_src(tmp_path / "bad_hooks_src")
    (bad_hooks_src / "hooks.json").write_text("{not valid json", encoding="utf-8")
    target1 = tmp_path / "target_bad_hooks"

    code1 = main(["install-plugin", "--target", str(target1), "--plugin-src", str(bad_hooks_src)])
    err1 = capsys.readouterr().err
    assert code1 == 1
    assert "hooks.json" in err1.lower()
    assert not target1.exists()

    bad_sidecar_src = _make_minimal_plugin_src(tmp_path / "bad_sidecar_src")
    (bad_sidecar_src / "sidecars" / "deskpet" / "sidecar.json").write_text(
        "{not valid json", encoding="utf-8"
    )
    target2 = tmp_path / "target_bad_sidecar"

    code2 = main(["install-plugin", "--target", str(target2), "--plugin-src", str(bad_sidecar_src)])
    err2 = capsys.readouterr().err
    assert code2 == 1
    assert "error:" in err2.lower()
    assert not target2.exists()

    valid_src = _make_minimal_plugin_src(tmp_path / "valid_src")
    target3 = tmp_path / "target_read_err"

    def _boom_read(_path: Path, **_kwargs):
        raise OSError("simulated read failure")

    monkeypatch.setattr(cli, "read_regular_file_text", _boom_read)
    code3 = main(["install-plugin", "--target", str(target3), "--plugin-src", str(valid_src)])
    err3 = capsys.readouterr().err
    assert code3 == 1
    assert "simulated read failure" in err3
    assert not target3.exists()


def test_install_plugin_allows_idempotent_reinstall_and_mode_switch(tmp_path: Path):
    target = tmp_path / "deskpet"

    assert main(["install-plugin", "--target", str(target)]) == 0
    assert (target / "sidecars" / "deskpet" / "sidecar.json").is_file()

    # Idempotent upgrade with sidecar
    assert main(["install-plugin", "--target", str(target)]) == 0
    assert (target / "sidecars" / "deskpet" / "sidecar.json").is_file()

    # Switch to --without-sidecar
    assert main(["install-plugin", "--target", str(target), "--without-sidecar"]) == 0
    assert not (target / "sidecars").exists()
    assert (target / "plugin.json").is_file()
    assert (target / "hooks.json").is_file()

    # Switch back to with-sidecar
    assert main(["install-plugin", "--target", str(target)]) == 0
    assert (target / "sidecars" / "deskpet" / "sidecar.json").is_file()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions check")
def test_install_plugin_preserves_parent_mode_and_hardens_target_on_posix(tmp_path: Path):
    parent = tmp_path / "shared_parent"
    parent.mkdir()
    os.chmod(parent, 0o755)  # noqa: S103 - intentionally permissive parent directory
    target = parent / "deskpet"

    assert main(["install-plugin", "--target", str(target)]) == 0
    assert stat.S_IMODE(parent.stat().st_mode) == 0o755
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert stat.S_IMODE((target / "scripts").stat().st_mode) == 0o700
    assert stat.S_IMODE((target / "sidecars" / "deskpet").stat().st_mode) == 0o700

    # Reinstalling into an existing permissive target still preserves parent and hardens target
    os.chmod(target, 0o755)  # noqa: S103 - intentionally permissive before reinstall check
    assert main(["install-plugin", "--target", str(target)]) == 0
    assert stat.S_IMODE(parent.stat().st_mode) == 0o755
    assert stat.S_IMODE(target.stat().st_mode) == 0o700


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions check")
def test_install_plugin_succeeds_when_parent_chmod_raises_eperm_on_posix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from deskpet import fs_safety

    parent = tmp_path / "shared_root_like_parent"
    parent.mkdir()
    os.chmod(parent, 0o755)  # noqa: S103 - intentionally permissive shared parent
    parent_st = parent.stat()
    parent_id = (parent_st.st_dev, parent_st.st_ino)

    real_fchmod = os.fchmod
    real_chmod = os.chmod

    def guarded_fchmod(fd: int, mode: int) -> None:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) == parent_id:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        real_fchmod(fd, mode)

    def guarded_chmod(path, mode: int, *args, **kwargs) -> None:
        st = os.stat(path)
        if (st.st_dev, st.st_ino) == parent_id:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(fs_safety.os, "fchmod", guarded_fchmod)
    monkeypatch.setattr(fs_safety.os, "chmod", guarded_chmod)

    target = parent / "deskpet"
    assert main(["install-plugin", "--target", str(target)]) == 0
    assert stat.S_IMODE(parent.stat().st_mode) == 0o755
    assert stat.S_IMODE(target.stat().st_mode) == 0o700


def test_install_plugin_relative_target_writes_absolute_paths_and_rejects_symlink_ancestors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    code = main(["install-plugin", "--target", "rel-plugin"])
    assert code == 0

    expected_target = Path(os.path.abspath(workdir / "rel-plugin"))
    expected_hook_script = str(expected_target / "scripts" / "run_hook.py")
    expected_server_script = str(expected_target / "sidecars" / "deskpet" / "server.py")
    assert Path(expected_hook_script).is_absolute()
    assert Path(expected_server_script).is_absolute()

    hooks = json.loads((expected_target / "hooks.json").read_text(encoding="utf-8"))
    commands = _all_hook_commands(hooks)
    assert commands
    for cmd in commands:
        assert expected_hook_script in cmd
        if os.name == "posix":
            assert shlex.split(cmd)[2] == expected_hook_script

    sidecar_cfg = json.loads(
        (expected_target / "sidecars" / "deskpet" / "sidecar.json").read_text(encoding="utf-8")
    )
    assert sidecar_cfg["args"] == [expected_server_script]

    # Relative targets under a symlinked ancestor must still be rejected
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    sym_rel = workdir / "sym_rel"
    try:
        os.symlink(outside, sym_rel, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    bad_code = main(["install-plugin", "--target", str(Path("sym_rel") / "rel-plugin")])
    assert bad_code != 0
    assert not (outside / "rel-plugin").exists()
