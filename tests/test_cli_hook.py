import importlib.util
import io
import json
from pathlib import Path

from deskpet.cli import main
from deskpet.hooks import MAX_HOOK_STDIN_BYTES, load_state_snapshot
from deskpet.models import PetState

RUN_HOOK_SCRIPT = Path(__file__).resolve().parents[1] / "plugin" / "scripts" / "run_hook.py"


def _load_run_hook_module():
    spec = importlib.util.spec_from_file_location("deskpet_run_hook", RUN_HOOK_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _CountingBuffer:
    def __init__(self, payload: bytes) -> None:
        self._buf = io.BytesIO(payload)
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._buf.read(size)
        self.bytes_read += len(chunk)
        return chunk


class _BinaryStdin:
    def __init__(self, payload: bytes) -> None:
        self.buffer = _CountingBuffer(payload)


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


def test_cli_hook_drops_oversized_stdin_and_exits_zero(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DESKPET_DATA_DIR", str(tmp_path))
    huge_payload = json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": "a" * (MAX_HOOK_STDIN_BYTES + 1024)}
    ).encode("utf-8")
    fake_stdin = _BinaryStdin(huge_payload)
    monkeypatch.setattr("sys.stdin", fake_stdin)

    code = main(["--hook-port", "1", "hook"])
    assert code == 0
    assert fake_stdin.buffer.bytes_read == MAX_HOOK_STDIN_BYTES + 1
    assert not (tmp_path / "state.json").exists()


def test_run_hook_script_bounds_stdin_and_exits_zero(tmp_path: Path, monkeypatch):
    mod = _load_run_hook_module()
    monkeypatch.setenv("DESKPET_DATA_DIR", str(tmp_path))

    huge_payload = json.dumps(
        {"hookEventName": "PreToolUse", "toolName": "b" * (MAX_HOOK_STDIN_BYTES + 1024)}
    ).encode("utf-8")
    oversized_stdin = _BinaryStdin(huge_payload)
    monkeypatch.setattr("sys.stdin", oversized_stdin)
    assert mod.main(["--port", "1"]) == 0
    assert oversized_stdin.buffer.bytes_read == MAX_HOOK_STDIN_BYTES + 1
    assert not (tmp_path / "state.json").exists()

    valid_payload = json.dumps(
        {"hookEventName": "PreToolUse", "toolName": "\x1b[31mrun_command\x00\r\n\x1b[0m"}
    ).encode("utf-8")
    monkeypatch.setattr("sys.stdin", _BinaryStdin(valid_payload))
    assert mod.main(["--port", "1"]) == 0
    snap = load_state_snapshot(tmp_path / "state.json")
    assert snap is not None
    assert snap.state == PetState.CODING
    assert snap.message == "Running..."
    assert snap.trigger == "PreToolUse:run_command"


def test_cli_hook_and_run_hook_accept_post_tool_use_error_over_64kib(tmp_path: Path, monkeypatch):
    large_payload = json.dumps(
        {
            "hookEventName": "PostToolUse",
            "toolResponse": {
                "isError": True,
                "output": "x" * (128 * 1024),
            },
        }
    ).encode("utf-8")
    assert len(large_payload) > 65536

    cli_data_dir = tmp_path / "cli"
    monkeypatch.setenv("DESKPET_DATA_DIR", str(cli_data_dir))
    monkeypatch.setattr("sys.stdin", _BinaryStdin(large_payload))
    assert main(["--hook-port", "1", "hook"]) == 0
    cli_snap = load_state_snapshot(cli_data_dir / "state.json")
    assert cli_snap is not None
    assert cli_snap.state == PetState.FAILED
    assert cli_snap.message == "ERR!"
    assert cli_snap.agent_busy is True
    assert cli_snap.trigger == "PostToolUse:error"

    mod = _load_run_hook_module()
    script_data_dir = tmp_path / "script"
    monkeypatch.setenv("DESKPET_DATA_DIR", str(script_data_dir))
    monkeypatch.setattr("sys.stdin", _BinaryStdin(large_payload))
    assert mod.main(["--port", "1"]) == 0
    script_snap = load_state_snapshot(script_data_dir / "state.json")
    assert script_snap is not None
    assert script_snap.state == PetState.FAILED
    assert script_snap.message == "ERR!"
    assert script_snap.agent_busy is True
    assert script_snap.trigger == "PostToolUse:error"
