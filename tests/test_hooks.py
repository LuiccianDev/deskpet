import multiprocessing
import os
import stat
import time
from pathlib import Path

import pytest

from deskpet.hooks import (
    MAX_STATE_FILE_BYTES,
    StateSnapshot,
    dispatch_hook_stdin,
    load_state_snapshot,
    map_hook_payload,
    resolve_bridge_port,
    save_state_snapshot,
    update_state_snapshot,
)
from deskpet.models import PetState


def test_map_hook_payload_covers_lifecycle_events():
    assert map_hook_payload({"hook_event_name": "SessionStart"}).state == PetState.WAVING
    ev_tool = map_hook_payload({"hook_event_name": "PreToolUse", "tool_name": "edit_file"})
    assert ev_tool.state == PetState.CODING
    assert ev_tool.agent_busy is True
    ev_err = map_hook_payload({"hook_event_name": "PostToolUse", "is_error": True})
    assert ev_err.state == PetState.FAILED
    ev_stop = map_hook_payload({"hook_event_name": "Stop"})
    assert ev_stop.state == PetState.REVIEW
    assert ev_stop.agent_busy is False


def test_map_hook_payload_supports_antigravity_camelcase_schema():
    ev_cmd = map_hook_payload({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command"}})
    assert ev_cmd is not None
    assert ev_cmd.state == PetState.CODING
    assert ev_cmd.message == "Running..."

    ev_err = map_hook_payload({"hookEventName": "PostToolUse", "toolResponse": {"isError": True}})
    assert ev_err is not None
    assert ev_err.state == PetState.FAILED

    ev_stop_err = map_hook_payload({"hookEventName": "Stop", "terminationReason": "ERROR"})
    assert ev_stop_err is not None
    assert ev_stop_err.state == PetState.FAILED
    assert ev_stop_err.agent_busy is False


def test_map_hook_payload_ignores_unknown_event():
    assert map_hook_payload({"hook_event_name": "UnknownEvent"}) is None


def test_resolve_bridge_port_validates_bounds(monkeypatch):
    assert resolve_bridge_port(-1) == 47890
    assert resolve_bridge_port(99999) == 47890
    assert resolve_bridge_port(49000) == 49000
    monkeypatch.setenv("DESKPET_PORT", "48123")
    assert resolve_bridge_port(None) == 48123
    monkeypatch.setenv("DESKPET_PORT", "99999")
    assert resolve_bridge_port(None) == 47890


def test_save_and_load_state_snapshot_roundtrip(tmp_path: Path):
    state_file = tmp_path / "state.json"
    snap = StateSnapshot(
        PetState.CODING,
        "Coding...",
        True,
        "kitsune",
        "hook:PreToolUse",
        "2026-12-07T22:00:00Z",
    )
    save_state_snapshot(state_file, snap)
    loaded = load_state_snapshot(state_file)
    assert loaded == snap


def test_dispatch_hook_stdin_survives_closed_port_and_bad_json(tmp_path: Path):
    state_file = tmp_path / "state.json"
    assert dispatch_hook_stdin("{bad", port=1, state_file=state_file, timeout_s=0.05) is False
    ok = dispatch_hook_stdin(
        '{"hookEventName": "Stop"}', port=1, state_file=state_file, timeout_s=0.05
    )
    assert ok is True
    snap = load_state_snapshot(state_file)
    assert snap is not None
    assert snap.state == PetState.REVIEW


def test_map_hook_payload_captures_trigger_hint():
    ev_cmd = map_hook_payload({"hookEventName": "PreToolUse", "toolName": "run_command"})
    assert ev_cmd is not None
    assert ev_cmd.trigger == "PreToolUse:run_command"

    ev_err = map_hook_payload({"hookEventName": "PostToolUse", "isError": True})
    assert ev_err is not None
    assert ev_err.trigger == "PostToolUse:error"


def _concurrent_update_worker(state_file_str: str, kwargs: dict) -> None:
    update_state_snapshot(Path(state_file_str), **kwargs)


def test_save_state_snapshot_enforces_permissions_and_rejects_symlinks(tmp_path: Path):
    state_dir = tmp_path / ".deskpet"
    state_file = state_dir / "state.json"
    snap = StateSnapshot(
        PetState.CODING,
        "Coding...",
        True,
        "kitsune",
        "hook:PreToolUse",
        "2026-12-07T22:00:00Z",
    )

    if os.name == "posix":
        old_umask = os.umask(0o022)
        try:
            save_state_snapshot(state_file, snap)
        finally:
            os.umask(old_umask)
        assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    else:
        save_state_snapshot(state_file, snap)

    foreign_dir = tmp_path / "foreign"
    foreign_dir.mkdir()
    foreign_state = foreign_dir / "state.json"
    foreign_state.write_text("original", encoding="utf-8")

    sym_parent = tmp_path / "sym_parent"
    try:
        os.symlink(foreign_dir, sym_parent, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    with pytest.raises(OSError):
        save_state_snapshot(sym_parent / "state.json", snap)
    assert foreign_state.read_text(encoding="utf-8") == "original"

    sym_target = state_dir / "sym_state.json"
    os.symlink(foreign_state, sym_target)
    with pytest.raises(OSError):
        save_state_snapshot(sym_target, snap)
    assert foreign_state.read_text(encoding="utf-8") == "original"


def test_update_state_snapshot_preserves_concurrent_multiprocess_writes(tmp_path: Path):
    state_file = tmp_path / ".deskpet" / "state.json"
    ctx = multiprocessing.get_context("spawn")
    worker_specs: list[dict] = [
        {"pet_id": "kitsune", "source": "sidecar"},
        {"state": PetState.CODING, "source": "hook:PreToolUse"},
        {"message": "Coding...", "source": "hook:PreToolUse"},
        {"agent_busy": True, "source": "hook:PreToolUse"},
        {"trigger": "PreToolUse:edit_file", "source": "hook:PreToolUse"},
    ]
    worker_specs.extend({"source": f"worker:{i}"} for i in range(20))

    procs = [
        ctx.Process(target=_concurrent_update_worker, args=(str(state_file), spec))
        for spec in worker_specs
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=15)
        assert proc.exitcode == 0

    final_snap = load_state_snapshot(state_file)
    assert final_snap is not None
    assert final_snap.pet_id == "kitsune"
    assert final_snap.state == PetState.CODING
    assert final_snap.message == "Coding..."
    assert final_snap.agent_busy is True
    assert final_snap.trigger == "PreToolUse:edit_file"


def test_load_state_snapshot_rejects_symlink_fifo_and_oversized(tmp_path: Path):
    real_state = tmp_path / "real_state.json"
    save_state_snapshot(
        real_state,
        StateSnapshot(PetState.IDLE, "", False, "amber", "test", "2026-12-07T22:00:00Z"),
    )

    sym_state = tmp_path / "sym_state.json"
    try:
        os.symlink(real_state, sym_state)
    except OSError:
        sym_state = None
    if sym_state is not None:
        assert load_state_snapshot(sym_state) is None

    oversized = tmp_path / "oversized.json"
    oversized.write_text(
        '{"state":"idle","message":"' + ("a" * (MAX_STATE_FILE_BYTES + 128)) + '"}',
        encoding="utf-8",
    )
    assert load_state_snapshot(oversized) is None

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "state.fifo"
        os.mkfifo(fifo)
        start = time.monotonic()
        assert load_state_snapshot(fifo) is None
        assert time.monotonic() - start < 1.0
