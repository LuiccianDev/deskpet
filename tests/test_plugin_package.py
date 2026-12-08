import json
from pathlib import Path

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
