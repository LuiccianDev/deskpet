import io
from pathlib import Path

from deskpet.cli import main
from deskpet.hooks import load_state_snapshot
from deskpet.models import PetState


def test_cli_hook_reads_stdin_and_always_exits_zero(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DESKPET_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO('{"hook_event_name": "PreToolUse", "tool_name": "run_command"}'),
    )
    code = main(["--hook-port", "1", "hook"])
    assert code == 0
    snap = load_state_snapshot(tmp_path / "state.json")
    assert snap is not None
    assert snap.state == PetState.CODING
    assert snap.message == "Running..."


def test_cli_hook_survives_malformed_stdin(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DESKPET_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO("{not json"))
    code = main(["--hook-port", "1", "hook"])
    assert code == 0
