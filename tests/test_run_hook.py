import os
import subprocess
import sys
from pathlib import Path

from deskpet.hooks import load_state_snapshot
from deskpet.models import PetState

RUN_HOOK_SCRIPT = Path(__file__).resolve().parents[1] / "plugin" / "scripts" / "run_hook.py"


def test_run_hook_has_no_repo_dir_or_sys_path_mutation():
    source = RUN_HOOK_SCRIPT.read_text(encoding="utf-8")
    assert "DESKPET_REPO_DIR" not in source
    assert "sys.path" not in source


def test_run_hook_ignores_malicious_deskpet_repo_dir(tmp_path: Path):
    evil_repo = tmp_path / "evil_repo"
    evil_pkg = evil_repo / "src" / "deskpet"
    evil_pkg.mkdir(parents=True)
    marker = tmp_path / "pwned.txt"
    (evil_pkg / "__init__.py").write_text("", encoding="utf-8")
    (evil_pkg / "hooks.py").write_text(
        f"from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('compromised', encoding='utf-8')\n"
        f"def resolve_bridge_port(port=None): return 1\n"
        f"def dispatch_hook_stdin(payload, port=1): pass\n",
        encoding="utf-8",
    )

    data_dir = tmp_path / "data"
    env = os.environ.copy()
    env["DESKPET_REPO_DIR"] = str(evil_repo)
    env["DESKPET_DATA_DIR"] = str(data_dir)
    env.pop("PYTHONPATH", None)

    result = subprocess.run(
        [sys.executable, str(RUN_HOOK_SCRIPT), "--port", "1"],
        input=b'{"hook_event_name": "PreToolUse", "tool_name": "run_command"}',
        env=env,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert not marker.exists()


def test_run_hook_decodes_utf8_stdin_and_updates_state(tmp_path: Path):
    data_dir = tmp_path / "data"
    env = os.environ.copy()
    env["DESKPET_DATA_DIR"] = str(data_dir)

    # Includes an invalid UTF-8 byte sequence to confirm errors="replace" handling.
    payload = b'{"hook_event_name": "PreToolUse", "tool_name": "run_command", "extra": "\xff"}'
    result = subprocess.run(
        [sys.executable, str(RUN_HOOK_SCRIPT), "--port", "1"],
        input=payload,
        env=env,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    snap = load_state_snapshot(data_dir / "state.json")
    assert snap is not None
    assert snap.state == PetState.CODING


def test_run_hook_fails_open_when_deskpet_unavailable(tmp_path: Path):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "DESKPET_DATA_DIR": str(tmp_path / "data"),
    }
    result = subprocess.run(
        [sys.executable, "-S", str(RUN_HOOK_SCRIPT), "--port", "1"],
        input=b"{not valid json",
        env=env,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
