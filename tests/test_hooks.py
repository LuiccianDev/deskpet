import io
import json
import multiprocessing
import os
import socket
import stat
import threading
import time
from pathlib import Path

import pytest

from deskpet.bridge import BridgeCallbacks, BridgeServer
from deskpet.fs_safety import advisory_file_lock
from deskpet.hooks import (
    DEFAULT_PET_ID,
    MAX_HOOK_STDIN_BYTES,
    MAX_MESSAGE_LEN,
    MAX_SOURCE_LEN,
    MAX_STATE_FILE_BYTES,
    MAX_TOOL_NAME_LEN,
    MAX_TRIGGER_LEN,
    MAX_UPDATED_AT_LEN,
    STATE_LOCK_FILENAME,
    StateSnapshot,
    dispatch_hook_stdin,
    load_state_snapshot,
    map_hook_payload,
    read_bounded_utf8_stdin,
    resolve_bridge_port,
    sanitize_text,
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


def _hold_state_lock_worker(lock_path_str: str, ready_event, release_event) -> None:
    with advisory_file_lock(Path(lock_path_str), timeout_s=2.0):
        ready_event.set()
        release_event.wait(timeout=5.0)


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
    worker_specs.extend({"source": f"worker:{i}"} for i in range(10))

    procs = [
        ctx.Process(target=_concurrent_update_worker, args=(str(state_file), spec))
        for spec in worker_specs
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=30)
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

    real_dir = tmp_path / "real_state_dir"
    real_dir.mkdir()
    save_state_snapshot(
        real_dir / "state.json",
        StateSnapshot(PetState.IDLE, "", False, "amber", "test", "2026-12-07T22:00:00Z"),
    )
    sym_dir = tmp_path / "sym_state_dir"
    try:
        os.symlink(real_dir, sym_dir, target_is_directory=True)
    except OSError:
        sym_dir = None
    if sym_dir is not None:
        assert load_state_snapshot(sym_dir / "state.json") is None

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


def test_read_bounded_utf8_stdin_enforces_byte_cap():
    class _CountingBinaryStream:
        def __init__(self, payload: bytes) -> None:
            self._buf = io.BytesIO(payload)
            self.bytes_read = 0

        def read(self, size: int = -1) -> bytes:
            chunk = self._buf.read(size)
            self.bytes_read += len(chunk)
            return chunk

    class _StdinWrapper:
        def __init__(self, payload: bytes) -> None:
            self.buffer = _CountingBinaryStream(payload)

    valid = _StdinWrapper(b'{"hookEventName": "Stop"}\xff')
    assert read_bounded_utf8_stdin(valid) == '{"hookEventName": "Stop"}\ufffd'

    oversized = _StdinWrapper(b"a" * (MAX_HOOK_STDIN_BYTES + 4096))
    assert read_bounded_utf8_stdin(oversized) == ""
    assert oversized.buffer.bytes_read == MAX_HOOK_STDIN_BYTES + 1

    exact = _StdinWrapper(b"x" * MAX_HOOK_STDIN_BYTES)
    assert len(read_bounded_utf8_stdin(exact)) == MAX_HOOK_STDIN_BYTES

    assert read_bounded_utf8_stdin(io.StringIO("ok")) == "ok"
    assert read_bounded_utf8_stdin(io.StringIO("a" * (MAX_HOOK_STDIN_BYTES + 1))) == ""
    assert read_bounded_utf8_stdin(io.StringIO("\u3042" * (MAX_HOOK_STDIN_BYTES // 2))) == ""


def test_sanitize_text_strips_ansi_control_chars_and_truncates():
    dirty = " \x1b[31mrun\x00\r\n\t\x1b]0;title\x07_cmd\x7f \x1b[0m"
    assert sanitize_text(dirty, max_len=64) == "run_cmd"
    assert sanitize_text("x" * 300, max_len=MAX_TOOL_NAME_LEN) == "x" * MAX_TOOL_NAME_LEN
    assert sanitize_text(None, max_len=32) == ""
    assert sanitize_text(123, max_len=32) == ""


def test_map_hook_payload_sanitizes_tool_name_and_handles_control_only_fallback():
    ev_dirty = map_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "toolName": "\x1b[31m" + ("a\x00\r\n" * 100) + "\x1b[0m",
        }
    )
    assert ev_dirty is not None
    assert ev_dirty.state == PetState.CODING
    assert ev_dirty.message == "Coding..."
    assert ev_dirty.trigger == f"PreToolUse:{'a' * 100}"
    assert len(ev_dirty.trigger) <= MAX_TRIGGER_LEN

    ev_long = map_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "toolName": "z" * 500,
        }
    )
    assert ev_long is not None
    assert ev_long.trigger == f"PreToolUse:{'z' * MAX_TOOL_NAME_LEN}"

    ev_ctrl_only = map_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "toolName": " \x00\r\n\t\x1b[31m\x1b[0m ",
        }
    )
    assert ev_ctrl_only is not None
    assert ev_ctrl_only.trigger == "PreToolUse"
    assert ev_ctrl_only.message == "Coding..."


def test_load_and_update_state_snapshot_sanitize_persisted_fields(tmp_path: Path):
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "state": "coding",
                "message": "\x1b[31mhi\x00\r\n" + ("m" * 300),
                "agentBusy": True,
                "petId": "../evil\x00pet",
                "source": "\x1b[31mhook:\x00\r\n" + ("s" * 200),
                "updatedAt": "\x1b[32m2026-12-07\x00\r\n" + ("u" * 200),
                "trigger": "PreToolUse:\x1b[32m\x00\r\n" + ("t" * 300),
            }
        ),
        encoding="utf-8",
    )
    loaded = load_state_snapshot(state_file)
    assert loaded is not None
    assert loaded.pet_id == DEFAULT_PET_ID
    assert all(ch not in loaded.message for ch in ("\x00", "\r", "\n", "\x1b"))
    assert all(ch not in loaded.trigger for ch in ("\x00", "\r", "\n", "\x1b"))
    assert all(ch not in loaded.source for ch in ("\x00", "\r", "\n", "\x1b"))
    assert all(ch not in loaded.updated_at for ch in ("\x00", "\r", "\n", "\x1b"))
    assert len(loaded.message) == MAX_MESSAGE_LEN
    assert len(loaded.trigger) == MAX_TRIGGER_LEN
    assert len(loaded.source) == MAX_SOURCE_LEN
    assert len(loaded.updated_at) == MAX_UPDATED_AT_LEN

    # Non-string JSON values for petId, source, and updatedAt must not stringify.
    for bad_value in ({"nested": 1}, ["list"], 12345, True, "amber\n", "a" * 65, "-leading"):
        state_file.write_text(
            json.dumps(
                {
                    "state": "idle",
                    "petId": bad_value,
                    "source": {"bad": "source"},
                    "updatedAt": [2026, 12, 7],
                }
            ),
            encoding="utf-8",
        )
        non_str_loaded = load_state_snapshot(state_file)
        assert non_str_loaded is not None
        assert non_str_loaded.pet_id == DEFAULT_PET_ID
        assert non_str_loaded.source == ""
        assert non_str_loaded.updated_at == ""

    updated = update_state_snapshot(
        state_file,
        state=PetState.REVIEW,
        message="\x1b[33mLGTM\x00\r\n!\x1b[0m",
        pet_id="../bad\x1b[31mid",
        trigger="Stop:\x00\r\nok",
        source="\x1b[31mhook:\x00\r\n" + ("x" * 200),
    )
    assert updated.message == "LGTM!"
    assert updated.trigger == "Stop:ok"
    assert updated.pet_id == DEFAULT_PET_ID
    assert all(ch not in updated.source for ch in ("\x00", "\r", "\n", "\x1b"))
    assert len(updated.source) == MAX_SOURCE_LEN
    assert updated.source.startswith("hook:x")

    # Valid pet_id is accepted and preserved across subsequent updates.
    valid_updated = update_state_snapshot(
        state_file,
        pet_id="kitsune",
        source="sidecar",
    )
    assert valid_updated.pet_id == "kitsune"
    assert valid_updated.source == "sidecar"
    preserved = update_state_snapshot(state_file, state=PetState.IDLE, source="hook:Stop")
    assert preserved.pet_id == "kitsune"


def test_dispatch_hook_stdin_rejects_oversized_and_stays_consistent_with_bridge(tmp_path: Path):
    from deskpet.hooks import default_bridge_token_file

    state_file = tmp_path / "state.json"
    received: list[tuple[PetState, str, bool, str]] = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy, "")),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
        on_trigger_event=lambda st, msg, busy, trig: received.append((st, msg, busy, trig)),
    )
    server = BridgeServer(cb, port=0, token_file=default_bridge_token_file(state_file))
    assert server.start() is True
    try:
        oversized_json = json.dumps(
            {"hookEventName": "PreToolUse", "toolName": "a" * (MAX_HOOK_STDIN_BYTES + 100)}
        )
        assert (
            dispatch_hook_stdin(
                oversized_json,
                port=server.port,
                state_file=state_file,
                timeout_s=1.0,
            )
            is False
        )
        assert not state_file.exists()
        assert received == []

        dirty_tool = "\x1b[31mrun_command\x00\r\n" + ("x" * 20000) + "\x1b[0m"
        payload = json.dumps({"hookEventName": "PreToolUse", "toolName": dirty_tool})
        assert len(payload.encode("utf-8")) < MAX_HOOK_STDIN_BYTES

        ok = dispatch_hook_stdin(
            payload,
            port=server.port,
            state_file=state_file,
            timeout_s=1.0,
        )
        assert ok is True
        snap = load_state_snapshot(state_file)
        assert snap is not None
        assert len(received) == 1
        st, msg, busy, trig = received[0]
        assert st == snap.state == PetState.CODING
        assert msg == snap.message == "Running..."
        assert busy == snap.agent_busy is True
        assert trig == snap.trigger
        assert len(trig) <= MAX_TRIGGER_LEN
        assert "\x00" not in trig and "\r" not in trig and "\n" not in trig and "\x1b" not in trig
    finally:
        server.stop()


def test_dispatch_hook_stdin_bypasses_environment_proxies(monkeypatch, tmp_path: Path):
    from deskpet.hooks import default_bridge_token_file

    state_file = tmp_path / "state.json"
    received = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy)),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0, token_file=default_bridge_token_file(state_file))
    assert server.start() is True

    proxy_hits: list[bool] = []
    proxy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    proxy_sock.bind(("127.0.0.1", 0))
    proxy_sock.listen(5)
    proxy_sock.settimeout(0.1)
    proxy_port = proxy_sock.getsockname()[1]
    stop_proxy = threading.Event()

    def _run_proxy() -> None:
        while not stop_proxy.is_set():
            try:
                conn, _ = proxy_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            proxy_hits.append(True)
            conn.close()

    proxy_thread = threading.Thread(target=_run_proxy, daemon=True)
    proxy_thread.start()
    try:
        proxy_url = f"http://127.0.0.1:{proxy_port}"
        for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(var, proxy_url)

        ok = dispatch_hook_stdin(
            '{"hookEventName": "Stop"}',
            port=server.port,
            state_file=state_file,
            timeout_s=1.0,
        )
        assert ok is True
        assert received == [(PetState.REVIEW, "LGTM!", False)]
        assert proxy_hits == []
    finally:
        stop_proxy.set()
        proxy_sock.close()
        proxy_thread.join(timeout=2.0)
        server.stop()


def test_dispatch_hook_stdin_authenticates_with_bridge_token_and_fails_open(tmp_path: Path):
    from deskpet.bridge import BridgeCallbacks, BridgeServer
    from deskpet.hooks import default_bridge_token_file

    state_file = tmp_path / "state.json"
    token_file = default_bridge_token_file(state_file)
    received = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy)),
        on_character=lambda _pid: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0, token_file=token_file)
    assert server.start() is True
    try:
        ok = dispatch_hook_stdin(
            '{"hookEventName": "PreToolUse", "toolName": "run_command"}',
            port=server.port,
            state_file=state_file,
            timeout_s=1.0,
        )
        assert ok is True
        assert received == [(PetState.CODING, "Running...", True)]

        # Missing token file beside a different state_file still fails open and returns True.
        isolated_state = tmp_path / "other" / "state.json"
        ok_missing = dispatch_hook_stdin(
            '{"hookEventName": "Stop"}',
            port=server.port,
            state_file=isolated_state,
            timeout_s=1.0,
        )
        assert ok_missing is True
        assert len(received) == 1
    finally:
        server.stop()


def test_read_bridge_token_rejects_symlink_fifo_and_oversized(tmp_path: Path):
    from deskpet.hooks import MAX_BRIDGE_TOKEN_BYTES, read_bridge_token

    valid = tmp_path / "bridge.token"
    valid.write_text("  valid-token-123  \n", encoding="utf-8")
    assert read_bridge_token(valid) == "valid-token-123"

    oversized = tmp_path / "oversized.token"
    oversized.write_text("x" * (MAX_BRIDGE_TOKEN_BYTES + 1), encoding="utf-8")
    assert read_bridge_token(oversized) is None

    sym = tmp_path / "sym.token"
    try:
        os.symlink(valid, sym)
    except OSError:
        sym = None
    if sym is not None:
        assert read_bridge_token(sym) is None

    real_dir = tmp_path / "real_token_dir"
    real_dir.mkdir()
    (real_dir / "bridge.token").write_text("valid-token-456\n", encoding="utf-8")
    sym_dir = tmp_path / "sym_token_dir"
    try:
        os.symlink(real_dir, sym_dir, target_is_directory=True)
    except OSError:
        sym_dir = None
    if sym_dir is not None:
        assert read_bridge_token(sym_dir / "bridge.token") is None

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "token.fifo"
        os.mkfifo(fifo)
        start = time.monotonic()
        assert read_bridge_token(fifo) is None
        assert time.monotonic() - start < 1.0


def test_update_state_snapshot_honors_lock_timeout_s(tmp_path: Path):
    state_file = tmp_path / ".deskpet" / "state.json"
    lock_path = state_file.parent / STATE_LOCK_FILENAME
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(target=_hold_state_lock_worker, args=(str(lock_path), ready, release))
    holder.start()
    try:
        assert ready.wait(timeout=5.0)
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            update_state_snapshot(
                state_file,
                state=PetState.CODING,
                source="test",
                lock_timeout_s=0.04,
            )
        elapsed = time.monotonic() - start
        assert elapsed < 0.5
    finally:
        release.set()
        holder.join(timeout=5.0)
        assert holder.exitcode == 0


def test_dispatch_hook_stdin_stays_under_budget_and_notifies_bridge_under_lock_contention(
    tmp_path: Path,
):
    from deskpet.hooks import default_bridge_token_file

    state_file = tmp_path / ".deskpet" / "state.json"
    lock_path = state_file.parent / STATE_LOCK_FILENAME
    received: list[tuple[PetState, str, bool, str]] = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy, "")),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
        on_trigger_event=lambda st, msg, busy, trig: received.append((st, msg, busy, trig)),
    )
    server = BridgeServer(cb, port=0, token_file=default_bridge_token_file(state_file))
    assert server.start() is True

    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(target=_hold_state_lock_worker, args=(str(lock_path), ready, release))
    holder.start()
    try:
        assert ready.wait(timeout=5.0)
        start = time.monotonic()
        ok = dispatch_hook_stdin(
            '{"hookEventName": "PreToolUse", "toolName": "edit_file"}',
            port=server.port,
            state_file=state_file,
        )
        elapsed = time.monotonic() - start
        assert ok is True
        assert elapsed < 0.2
        assert received == [(PetState.CODING, "Coding...", True, "PreToolUse:edit_file")]
    finally:
        release.set()
        holder.join(timeout=5.0)
        assert holder.exitcode == 0
        server.stop()


def test_dispatch_hook_stdin_passes_remaining_budget_to_http_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from deskpet import hooks

    state_file = tmp_path / "state.json"
    seen_timeouts: list[float] = []

    def fake_update(*_args, **kwargs):
        assert kwargs["lock_timeout_s"] == pytest.approx(0.05)
        time.sleep(0.04)

    def fake_post(_port: int, _payload: dict, *, timeout_s: float, token: str | None = None):
        seen_timeouts.append(timeout_s)

    monkeypatch.setattr(hooks, "update_state_snapshot", fake_update)
    monkeypatch.setattr(hooks, "_post_loopback_event", fake_post)

    ok = dispatch_hook_stdin(
        '{"hookEventName": "Stop"}',
        port=47890,
        state_file=state_file,
        timeout_s=0.2,
    )
    assert ok is True
    assert len(seen_timeouts) == 1
    assert 0.0 < seen_timeouts[0] < 0.19


def test_run_hook_script_only_imports_minimal_stdlib():
    import ast

    script_path = Path(__file__).resolve().parents[1] / "plugin" / "scripts" / "run_hook.py"
    tree = ast.parse(script_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert imported <= {
        "__future__",
        "errno",
        "fcntl",
        "json",
        "msvcrt",
        "os",
        "socket",
        "sys",
        "time",
    }


def test_run_hook_parity_with_deskpet_hooks_across_all_lifecycle_events(tmp_path: Path):
    import subprocess
    import sys

    script_path = Path(__file__).resolve().parents[1] / "plugin" / "scripts" / "run_hook.py"
    cases: list[dict] = [
        {"hook_event_name": "SessionStart"},
        {"hookEventName": "SessionStart"},
        {"hook_event_name": "PreInvocation"},
        {"hookEventName": "PreInvocation"},
        {"hook_event_name": "PreToolUse", "tool_name": "edit_file"},
        {"hookEventName": "PreToolUse", "toolName": "run_command"},
        {"hookEventName": "PreToolUse", "toolCall": {"name": "execute_command"}},
        {
            "hookEventName": "PreToolUse",
            "toolName": "\x1b[31mrun_command\x00\r\n\x1b]0;title\x07\x1b[0m",
        },
        {"hookEventName": "PreToolUse", "toolName": " \x00\r\n\x1b[31m\x1b[0m "},
        {"hook_event_name": "PostToolUse"},
        {"hook_event_name": "PostToolUse", "is_error": True},
        {"hookEventName": "PostToolUse", "isError": True},
        {"hookEventName": "PostToolUse", "toolResponse": {"isError": True}},
        {"hook_event_name": "PostToolUse", "tool_response": {"error": "boom"}},
        {"hook_event_name": "PostInvocation"},
        {"hookEventName": "PostInvocation"},
        {"hook_event_name": "Stop"},
        {"hookEventName": "Stop", "terminationReason": "ERROR"},
        {"event": "Stop", "error": True},
        {"hookEventName": "UnknownEvent"},
        {},
    ]

    for idx, payload in enumerate(cases):
        expected_event = map_hook_payload(payload)
        runner_dir = tmp_path / f"runner_{idx}"
        ref_dir = tmp_path / f"ref_{idx}"
        # Seed a custom petId so we also verify read-modify-write preservation.
        for directory in (runner_dir, ref_dir):
            save_state_snapshot(
                directory / "state.json",
                StateSnapshot(
                    PetState.IDLE,
                    "init",
                    False,
                    "kitsune",
                    "seed",
                    "2026-12-07T22:00:00Z",
                    "seed",
                ),
            )

        env = os.environ.copy()
        env["DESKPET_DATA_DIR"] = str(runner_dir)
        env.pop("DESKPET_PORT", None)
        proc = subprocess.run(
            [sys.executable, "-S", str(script_path), "--port=1"],
            input=json.dumps(payload).encode("utf-8"),
            env=env,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0
        runner_snap = load_state_snapshot(runner_dir / "state.json")
        assert runner_snap is not None

        if expected_event is None:
            assert runner_snap.source == "seed"
            assert runner_snap.pet_id == "kitsune"
            continue

        ref_snap = update_state_snapshot(
            ref_dir / "state.json",
            state=expected_event.state,
            message=expected_event.message,
            agent_busy=expected_event.agent_busy,
            source=expected_event.source,
            trigger=expected_event.trigger,
        )
        assert runner_snap.state == ref_snap.state
        assert runner_snap.message == ref_snap.message
        assert runner_snap.agent_busy == ref_snap.agent_busy
        assert runner_snap.pet_id == ref_snap.pet_id == "kitsune"
        assert runner_snap.source == ref_snap.source
        assert runner_snap.trigger == ref_snap.trigger
        assert runner_snap.updated_at.endswith("Z")


def test_run_hook_raw_socket_posts_to_live_bridge_server(tmp_path: Path):
    import subprocess
    import sys

    from deskpet.hooks import default_bridge_token_file

    script_path = Path(__file__).resolve().parents[1] / "plugin" / "scripts" / "run_hook.py"
    state_file = tmp_path / "state.json"
    received: list[tuple[PetState, str, bool, str]] = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy, "")),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
        on_trigger_event=lambda st, msg, busy, trig: received.append((st, msg, busy, trig)),
    )
    server = BridgeServer(cb, port=0, token_file=default_bridge_token_file(state_file))
    assert server.start() is True
    try:
        env = os.environ.copy()
        env["DESKPET_DATA_DIR"] = str(tmp_path)
        proc = subprocess.run(
            [sys.executable, "-S", str(script_path), "--port", str(server.port)],
            input=b'{"hookEventName": "PreToolUse", "toolName": "run_command"}',
            env=env,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0
        assert proc.stderr == b""
        assert received == [(PetState.CODING, "Running...", True, "PreToolUse:run_command")]
    finally:
        server.stop()


def test_deskpet_package_import_loads_version_lazily():
    import subprocess
    import sys

    probe = (
        "import sys, deskpet; "
        "assert 'tomllib' not in sys.modules; "
        "assert 'importlib.metadata' not in sys.modules; "
        "ver = deskpet.__version__; "
        "assert isinstance(ver, str) and len(ver) > 0; "
        "print(ver)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip()


def test_large_post_tool_use_error_payload_over_64kib_updates_state(tmp_path: Path):
    assert MAX_HOOK_STDIN_BYTES == 2 * 1024 * 1024

    class _StdinWrapper:
        def __init__(self, payload: bytes) -> None:
            self.buffer = io.BytesIO(payload)

    raw_payload = json.dumps(
        {
            "hookEventName": "PostToolUse",
            "toolResponse": {
                "isError": True,
                "output": "e" * (128 * 1024),
            },
        }
    ).encode("utf-8")
    assert len(raw_payload) > 65536

    decoded = read_bounded_utf8_stdin(_StdinWrapper(raw_payload))
    assert decoded != ""

    state_file = tmp_path / "state.json"
    ok = dispatch_hook_stdin(decoded, port=1, state_file=state_file, timeout_s=0.05)
    assert ok is True
    snap = load_state_snapshot(state_file)
    assert snap is not None
    assert snap.state == PetState.FAILED
    assert snap.message == "ERR!"
    assert snap.agent_busy is True
    assert snap.trigger == "PostToolUse:error"


def test_load_state_snapshot_and_dispatch_hook_stdin_handle_deeply_nested_json(tmp_path: Path):
    nested = "[" * 10000 + "]" * 10000
    assert len(nested) == 20000

    state_file = tmp_path / "state.json"
    state_file.write_text(nested, encoding="utf-8")
    assert load_state_snapshot(state_file) is None

    ok = dispatch_hook_stdin(nested, port=1, state_file=tmp_path / "out.json", timeout_s=0.05)
    assert ok is False


def test_read_bridge_token_rejects_non_ascii_and_crlf(tmp_path: Path):
    from deskpet.hooks import read_bridge_token

    non_ascii = tmp_path / "non_ascii.token"
    non_ascii.write_text("tok\u00e9n", encoding="utf-8")
    assert read_bridge_token(non_ascii) is None

    with_cr = tmp_path / "cr.token"
    with_cr.write_bytes(b"abc\rdef")
    assert read_bridge_token(with_cr) is None

    with_lf = tmp_path / "lf.token"
    with_lf.write_bytes(b"abc\ndef")
    assert read_bridge_token(with_lf) is None


def test_post_loopback_event_omits_non_ascii_token_without_crashing():
    from deskpet.hooks import _post_loopback_event

    captured: list[bytes] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(2.0)
    port = srv.getsockname()[1]

    def _serve() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(1.0)
                captured.append(conn.recv(4096))
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
        except OSError:
            pass

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        bad_tok = "tok\u00e9n"
        _post_loopback_event(port, {"state": "coding"}, timeout_s=1.0, token=bad_tok)
        thread.join(timeout=2.0)
    finally:
        srv.close()

    assert len(captured) == 1
    raw_req = captured[0].decode("ascii", errors="replace")
    assert raw_req.startswith("POST /event HTTP/1.1\r\n")
    assert "Authorization:" not in raw_req


def _start_loopback_responder(handler):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    srv.settimeout(0.1)
    port = srv.getsockname()[1]
    stop_event = threading.Event()
    accepted = threading.Event()

    def _serve() -> None:
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            accepted.set()
            with conn:
                conn.settimeout(0.5)
                try:
                    conn.recv(4096)
                    handler(conn, stop_event)
                except OSError:
                    pass

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()

    def _close() -> None:
        stop_event.set()
        srv.close()
        thread.join(timeout=2.0)

    return port, accepted, _close


def test_dispatch_hook_stdin_caps_fast_streaming_response(tmp_path: Path):
    def _stream_handler(conn: socket.socket, stop_event: threading.Event) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\n")
        chunk = b"x" * 4096
        for _ in range(1000):
            if stop_event.is_set():
                break
            conn.sendall(chunk)
            time.sleep(0.002)

    port, accepted, close_server = _start_loopback_responder(_stream_handler)
    try:
        state_file = tmp_path / "state.json"
        start = time.monotonic()
        ok = dispatch_hook_stdin(
            '{"hookEventName": "Stop"}',
            port=port,
            state_file=state_file,
            timeout_s=0.2,
        )
        elapsed = time.monotonic() - start
        assert ok is True
        assert accepted.is_set()
        assert elapsed < 0.8
        snap = load_state_snapshot(state_file)
        assert snap is not None
        assert snap.state == PetState.REVIEW
    finally:
        close_server()


def test_dispatch_hook_stdin_enforces_monotonic_deadline_against_trickling_listener(
    tmp_path: Path,
):
    def _trickle_handler(conn: socket.socket, stop_event: threading.Event) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        for _ in range(40):
            if stop_event.is_set():
                break
            conn.sendall(b"a")
            time.sleep(0.05)

    port, accepted, close_server = _start_loopback_responder(_trickle_handler)
    try:
        state_file = tmp_path / "state.json"
        start = time.monotonic()
        ok = dispatch_hook_stdin(
            '{"hookEventName": "Stop"}',
            port=port,
            state_file=state_file,
            timeout_s=0.2,
        )
        elapsed = time.monotonic() - start
        assert ok is True
        assert accepted.is_set()
        assert elapsed < 0.8
        snap = load_state_snapshot(state_file)
        assert snap is not None
        assert snap.state == PetState.REVIEW
    finally:
        close_server()


def test_post_loopback_event_returns_early_on_non_positive_timeout():
    from deskpet.hooks import _post_loopback_event

    def _noop_handler(_conn: socket.socket, _stop_event: threading.Event) -> None:
        pass

    port, accepted, close_server = _start_loopback_responder(_noop_handler)
    try:
        _post_loopback_event(port, {"state": "idle"}, timeout_s=0.0)
        _post_loopback_event(port, {"state": "idle"}, timeout_s=-0.5)
        assert not accepted.is_set()
    finally:
        close_server()

