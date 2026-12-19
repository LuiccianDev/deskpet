import errno
import importlib.util
import io
import json
import multiprocessing
import os
import runpy
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from deskpet import fs_safety, hooks
from deskpet.bridge import BridgeCallbacks, BridgeServer
from deskpet.fs_safety import advisory_file_lock
from deskpet.hooks import (
    StateSnapshot,
    default_bridge_token_file,
    load_state_snapshot,
    save_state_snapshot,
)
from deskpet.models import PetState

RUN_HOOK_SCRIPT = Path(__file__).resolve().parents[1] / "plugin" / "scripts" / "run_hook.py"


def _hold_state_lock_worker(lock_path_str: str, ready_event, release_event) -> None:
    with advisory_file_lock(Path(lock_path_str), timeout_s=2.0):
        ready_event.set()
        release_event.wait(timeout=5.0)


def _update_pet_id_under_lock_worker(
    state_dir_str: str, ready_event, hold_s: float, new_pet_id: str
) -> None:
    state_dir = Path(state_dir_str)
    lock_path = state_dir / hooks.STATE_LOCK_FILENAME
    state_path = state_dir / "state.json"
    with advisory_file_lock(lock_path, timeout_s=2.0):
        ready_event.set()
        time.sleep(hold_s)
        save_state_snapshot(
            state_path,
            StateSnapshot(
                state=PetState.IDLE,
                message="",
                agent_busy=False,
                pet_id=new_pet_id,
                source="ui:switch",
                updated_at="2026-01-01T00:00:00Z",
                trigger="switch",
            ),
        )


def _load_run_hook_module():
    spec = importlib.util.spec_from_file_location("deskpet_run_hook_test", RUN_HOOK_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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


def test_run_hook_read_utf8_stdin_handles_none_zero_and_text_mode_fallback(
    monkeypatch: pytest.MonkeyPatch,
):
    mod = _load_run_hook_module()

    monkeypatch.setattr(mod.sys, "stdin", None)
    assert mod._read_utf8_stdin() == ""

    monkeypatch.setattr(mod.sys, "stdin", io.StringIO("hello"))
    assert mod._read_utf8_stdin(max_bytes=0) == ""

    # Text-mode fallback (no .buffer attribute): empty, oversized UTF-8, and valid text
    monkeypatch.setattr(mod.sys, "stdin", io.StringIO(""))
    assert mod._read_utf8_stdin() == ""

    monkeypatch.setattr(mod.sys, "stdin", io.StringIO("é" * 6))
    assert mod._read_utf8_stdin(max_bytes=10) == ""

    monkeypatch.setattr(mod.sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}'))
    assert mod._read_utf8_stdin(max_bytes=64) == '{"hook_event_name": "Stop"}'


def test_run_hook_main_suppresses_exceptions_and_dunder_main_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from deskpet.hooks import load_state_snapshot
    from deskpet.models import PetState

    mod = _load_run_hook_module()

    monkeypatch.setattr(mod.sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}'))
    monkeypatch.setattr(
        mod,
        "_read_utf8_stdin",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("unexpected failure")),
    )
    assert mod.main(["--port", "1"]) == 0

    data_dir = tmp_path / "hook_data"
    monkeypatch.setenv("DESKPET_DATA_DIR", str(data_dir))
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}'))
    monkeypatch.setattr(sys, "argv", [str(RUN_HOOK_SCRIPT), "--port", "1"])
    with pytest.raises(SystemExit) as exc_info:
        runpy.run_path(str(RUN_HOOK_SCRIPT), run_name="__main__")
    assert exc_info.value.code == 0
    snap = load_state_snapshot(data_dir / "state.json")
    assert snap is not None
    assert snap.state == PetState.REVIEW
    assert snap.agent_busy is False


def test_run_hook_uses_descriptor_fchmod_and_matches_lock_protocol_constants():
    source = RUN_HOOK_SCRIPT.read_text(encoding="utf-8")
    assert "os.chmod(" not in source
    assert "O_NOFOLLOW" in source
    assert "os.fchmod" in source

    mod = _load_run_hook_module()
    assert mod.STATE_LOCK_FILENAME == hooks.STATE_LOCK_FILENAME
    assert mod.DEFAULT_HOOK_TIMEOUT_S == hooks.DEFAULT_HOOK_TIMEOUT_S
    assert mod.MAX_HOOK_LOCK_TIMEOUT_S == hooks.MAX_HOOK_LOCK_TIMEOUT_S
    assert mod.LOCK_POLL_INTERVAL_S == fs_safety.DEFAULT_LOCK_POLL_INTERVAL_S


def test_run_hook_times_out_and_skips_state_write_when_lock_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    state_path = data_dir / "state.json"
    lock_path = data_dir / hooks.STATE_LOCK_FILENAME
    save_state_snapshot(
        state_path,
        StateSnapshot(
            state=PetState.IDLE,
            message="",
            agent_busy=False,
            pet_id="neko-chan",
            source="ui:switch",
            updated_at="2026-01-01T00:00:00Z",
            trigger="switch",
        ),
    )

    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(target=_hold_state_lock_worker, args=(str(lock_path), ready, release))
    holder.start()
    try:
        assert ready.wait(timeout=5.0)

        # Standalone python -S execution fails open with rc=0 and does not clobber state.json.
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "DESKPET_DATA_DIR": str(data_dir),
        }
        result = subprocess.run(
            [sys.executable, "-S", str(RUN_HOOK_SCRIPT), "--port", "1"],
            input=b'{"hook_event_name": "PreToolUse", "tool_name": "run_command"}',
            env=env,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0
        snap = load_state_snapshot(state_path)
        assert snap is not None
        assert snap.state == PetState.IDLE
        assert snap.pet_id == "neko-chan"

        # In-process timing verifies lock wait is capped at 50 ms within the 200 ms budget
        # and only the remaining budget is passed to the loopback bridge connection.
        mod = _load_run_hook_module()
        seen_timeouts: list[float] = []

        def _fast_refuse(_addr, timeout=None):
            if timeout is not None:
                seen_timeouts.append(timeout)
            raise ConnectionRefusedError("closed")

        monkeypatch.setattr(mod.socket, "create_connection", _fast_refuse)
        monkeypatch.setenv("DESKPET_DATA_DIR", str(data_dir))
        monkeypatch.setattr(
            mod.sys,
            "stdin",
            io.StringIO('{"hook_event_name": "PreToolUse", "tool_name": "run_command"}'),
        )
        start = time.monotonic()
        rc = mod.main(["--port", "1"])
        elapsed = time.monotonic() - start
        assert rc == 0
        assert elapsed < 0.2
        assert len(seen_timeouts) == 1
        assert 0.0 < seen_timeouts[0] < mod.DEFAULT_HOOK_TIMEOUT_S
        snap_after = load_state_snapshot(state_path)
        assert snap_after is not None
        assert snap_after.state == PetState.IDLE
        assert snap_after.pet_id == "neko-chan"
    finally:
        release.set()
        holder.join(timeout=5.0)
        assert holder.exitcode == 0


def test_run_hook_waits_for_lock_and_preserves_updated_pet_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    state_path = data_dir / "state.json"
    save_state_snapshot(
        state_path,
        StateSnapshot(
            state=PetState.IDLE,
            message="",
            agent_busy=False,
            pet_id="ryu-chan",
            source="init",
            updated_at="2026-01-01T00:00:00Z",
            trigger="init",
        ),
    )

    mod = _load_run_hook_module()
    monkeypatch.setattr(mod, "MAX_HOOK_LOCK_TIMEOUT_S", 0.5)
    monkeypatch.setattr(mod, "DEFAULT_HOOK_TIMEOUT_S", 1.0)
    monkeypatch.setattr(
        mod.socket,
        "create_connection",
        lambda *_a, **_kw: (_ for _ in ()).throw(ConnectionRefusedError("closed")),
    )
    monkeypatch.setenv("DESKPET_DATA_DIR", str(data_dir))
    monkeypatch.setattr(
        mod.sys,
        "stdin",
        io.StringIO('{"hook_event_name": "PreToolUse", "tool_name": "edit_file"}'),
    )

    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    writer = ctx.Process(
        target=_update_pet_id_under_lock_worker,
        args=(str(data_dir), ready, 0.02, "neko-chan"),
    )
    writer.start()
    try:
        assert ready.wait(timeout=5.0)
        assert mod.main(["--port", "1"]) == 0
    finally:
        writer.join(timeout=5.0)
        assert writer.exitcode == 0

    snap = load_state_snapshot(state_path)
    assert snap is not None
    assert snap.state == PetState.CODING
    assert snap.pet_id == "neko-chan"


def test_run_hook_recovers_from_deeply_nested_state_and_nested_stdin(tmp_path: Path):
    nested = "[" * 10000 + "]" * 10000
    assert len(nested) == 20000

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "state.json").write_text(nested, encoding="utf-8")

    env = os.environ.copy()
    env["DESKPET_DATA_DIR"] = str(data_dir)
    proc = subprocess.run(
        [sys.executable, "-S", str(RUN_HOOK_SCRIPT), "--port", "1"],
        input=b'{"hook_event_name": "PreToolUse", "tool_name": "run_command"}',
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0
    snap = load_state_snapshot(data_dir / "state.json")
    assert snap is not None
    assert snap.pet_id == "ryu-chan"
    assert snap.state == PetState.CODING

    proc_nested_stdin = subprocess.run(
        [sys.executable, "-S", str(RUN_HOOK_SCRIPT), "--port", "1"],
        input=nested.encode("utf-8"),
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc_nested_stdin.returncode == 0


def test_run_hook_delivers_loopback_post_when_token_is_non_ascii(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "bridge.token").write_text("tok\u00e9n\n", encoding="utf-8")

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
        env = os.environ.copy()
        env["DESKPET_DATA_DIR"] = str(data_dir)
        proc = subprocess.run(
            [sys.executable, "-S", str(RUN_HOOK_SCRIPT), "--port", str(port)],
            input=b'{"hook_event_name": "Stop"}',
            env=env,
            capture_output=True,
            check=False,
        )
        thread.join(timeout=2.0)
    finally:
        srv.close()

    assert proc.returncode == 0
    assert len(captured) == 1
    raw_req = captured[0].decode("ascii", errors="replace")
    assert raw_req.startswith("POST /event HTTP/1.1\r\n")
    assert "Authorization:" not in raw_req


def test_run_hook_slow_trickle_response_respects_wall_clock_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mod = _load_run_hook_module()
    stop_server = threading.Event()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def _serve() -> None:
        server.settimeout(2.0)
        try:
            conn, _addr = server.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(1.0)
            try:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                for _ in range(60):
                    if stop_server.is_set():
                        break
                    time.sleep(0.04)
                    conn.sendall(b"x")
            except OSError:
                pass

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("DESKPET_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(mod.sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}'))
        start = time.monotonic()
        rc = mod.main(["--port", str(port)])
        elapsed = time.monotonic() - start
        assert rc == 0
        assert elapsed < 0.8
    finally:
        stop_server.set()
        server.close()
        thread.join(timeout=2.0)


def test_run_hook_oversized_response_is_capped_at_64kib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mod = _load_run_hook_module()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    recv_sizes: list[int] = []

    def _serve() -> None:
        server.settimeout(2.0)
        try:
            conn, _addr = server.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(1.0)
            try:
                conn.recv(4096)
                header = b"HTTP/1.1 200 OK\r\n\r\n"
                conn.sendall(header + b"a" * (256 * 1024))
            except OSError:
                pass

    real_create_connection = mod.socket.create_connection

    class _CountingSocket:
        def __init__(self, inner: socket.socket) -> None:
            self._inner = inner

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._inner.__exit__(exc_type, exc, tb)

        def settimeout(self, value: float | None) -> None:
            self._inner.settimeout(value)

        def sendall(self, data: bytes) -> None:
            self._inner.sendall(data)

        def recv(self, bufsize: int) -> bytes:
            chunk = self._inner.recv(bufsize)
            recv_sizes.append(len(chunk))
            return chunk

    monkeypatch.setattr(
        mod.socket,
        "create_connection",
        lambda address, timeout=None: _CountingSocket(
            real_create_connection(address, timeout=timeout)
        ),
    )

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("DESKPET_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(mod.sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}'))
        assert mod.main(["--port", str(port)]) == 0
        assert sum(recv_sizes) == mod.MAX_BRIDGE_RESPONSE_BYTES
    finally:
        server.close()
        thread.join(timeout=2.0)


def test_run_hook_skips_bridge_post_when_budget_exhausted_after_write_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mod = _load_run_hook_module()
    connect_called = False

    def _slow_write(_state_dir: str, _event: dict, **_kwargs) -> None:
        time.sleep(mod.DEFAULT_HOOK_TIMEOUT_S + 0.03)

    def _fail_connect(*_args, **_kwargs):
        nonlocal connect_called
        connect_called = True
        raise AssertionError("socket.create_connection should not be called when budget is 0")

    monkeypatch.setenv("DESKPET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(mod.sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}'))
    monkeypatch.setattr(mod, "_write_state", _slow_write)
    monkeypatch.setattr(mod.socket, "create_connection", _fail_connect)

    assert mod.main(["--port", "47890"]) == 0
    assert connect_called is False


def test_run_hook_state_lock_contention_aborts_write_and_still_posts_to_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mod = _load_run_hook_module()
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    state_file = data_dir / "state.json"
    initial = {
        "state": "idle",
        "message": "keep",
        "agentBusy": False,
        "petId": "kitsune",
        "source": "seed",
        "updatedAt": "2026-12-07T22:00:00Z",
        "trigger": "seed",
    }
    state_file.write_text(json.dumps(initial), encoding="utf-8")
    lock_path = data_dir / ".state.lock"

    received_request = threading.Event()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def _serve() -> None:
        server.settimeout(2.0)
        try:
            conn, _addr = server.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(1.0)
            try:
                data = conn.recv(4096)
                if b"POST /event HTTP/1.1" in data:
                    received_request.set()
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
            except OSError:
                pass

    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(target=_hold_state_lock_worker, args=(str(lock_path), ready, release))
    holder.start()
    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        assert ready.wait(timeout=5.0)
        monkeypatch.setenv("DESKPET_DATA_DIR", str(data_dir))
        monkeypatch.setattr(mod.sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}'))
        start = time.monotonic()
        assert mod.main(["--port", str(port)]) == 0
        elapsed = time.monotonic() - start
        assert elapsed < 0.8
        assert received_request.wait(timeout=1.0)
        # Existing state.json must remain untouched when .state.lock timed out.
        assert json.loads(state_file.read_text(encoding="utf-8")) == initial
    finally:
        release.set()
        holder.join(timeout=5.0)
        server.close()
        thread.join(timeout=2.0)
        assert holder.exitcode == 0


def test_run_hook_rejects_symlinked_lock_file(tmp_path: Path):
    mod = _load_run_hook_module()
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    outside = tmp_path / "outside.lock"
    outside.write_text("keep", encoding="utf-8")
    sym_lock = data_dir / ".state.lock"
    try:
        os.symlink(outside, sym_lock)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    event = {
        "state": "review",
        "message": "LGTM!",
        "agentBusy": False,
        "source": "hook:Stop",
        "trigger": "Stop",
    }
    mod._write_state(str(data_dir), event)
    assert not (data_dir / "state.json").exists()
    assert outside.read_text(encoding="utf-8") == "keep"


def test_run_hook_hardens_dir_via_fchmod_and_rejects_symlinked_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mod = _load_run_hook_module()
    event = {
        "state": "review",
        "message": "LGTM!",
        "agentBusy": False,
        "source": "hook:Stop",
        "trigger": "Stop",
    }

    if os.name == "posix":
        data_dir = tmp_path / "permissive"
        data_dir.mkdir(mode=0o755)
        os.chmod(data_dir, 0o755)  # noqa: S103 - intentionally permissive before tightening check
        with monkeypatch.context() as mp:
            mp.setattr(
                mod.os,
                "chmod",
                lambda *_a, **_kw: (_ for _ in ()).throw(
                    AssertionError("path-based os.chmod should not be called")
                ),
            )
            mod._write_state(str(data_dir), event)
        assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((data_dir / hooks.STATE_LOCK_FILENAME).stat().st_mode) == 0o600
        assert (data_dir / "state.json").exists()

    real_dir = tmp_path / "real_target"
    real_dir.mkdir(mode=0o755)
    if os.name == "posix":
        os.chmod(real_dir, 0o755)  # noqa: S103 - intentionally permissive to verify untouched
    sym_dir = tmp_path / "sym_dir"
    try:
        os.symlink(real_dir, sym_dir, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    mod._write_state(str(sym_dir), event)
    assert not (real_dir / "state.json").exists()
    if os.name == "posix":
        assert stat.S_IMODE(real_dir.stat().st_mode) == 0o755


def test_run_hook_rejects_junctions_non_dir_non_regular_lock_and_handles_windows_lstat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mod = _load_run_hook_module()
    event = {
        "state": "review",
        "message": "LGTM!",
        "agentBusy": False,
        "source": "hook:Stop",
        "trigger": "Stop",
    }

    # Mocked Windows junction detection on state_dir
    junction_dir = tmp_path / "junction_dir"
    junction_dir.mkdir()
    monkeypatch.setattr(
        mod.os.path,
        "isjunction",
        lambda p: os.path.abspath(p) == str(junction_dir),
        raising=False,
    )
    assert mod._verify_and_harden_dir(str(junction_dir), 0o700) is False
    mod._write_state(str(junction_dir), event)
    assert not (junction_dir / "state.json").exists()

    # Mocked Windows junction detection on .state.lock
    j_lock_dir = tmp_path / "j_lock_dir"
    j_lock_dir.mkdir()
    j_lock_path = j_lock_dir / hooks.STATE_LOCK_FILENAME
    monkeypatch.setattr(
        mod.os.path,
        "isjunction",
        lambda p: os.path.abspath(p) == str(j_lock_path),
        raising=False,
    )
    mod._write_state(str(j_lock_dir), event)
    assert not (j_lock_dir / "state.json").exists()
    monkeypatch.undo()

    # Non-directory fstat check on POSIX
    target_dir = tmp_path / "target_dir"
    target_dir.mkdir()
    if os.name == "posix":
        monkeypatch.setattr(
            mod.os,
            "fstat",
            lambda _fd: SimpleNamespace(st_mode=stat.S_IFREG | 0o600),
        )
        assert mod._verify_and_harden_dir(str(target_dir), 0o700) is False
        monkeypatch.undo()

    # Non-regular lock file guard
    nonreg_dir = tmp_path / "nonreg_lock_dir"
    nonreg_dir.mkdir()
    real_fstat = os.fstat
    calls = 0

    def _fstat_fifo_for_lock(fd: int):
        nonlocal calls
        calls += 1
        st = real_fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            return st
        return SimpleNamespace(st_mode=stat.S_IFIFO | 0o600)

    monkeypatch.setattr(mod.os, "fstat", _fstat_fifo_for_lock)
    mod._write_state(str(nonreg_dir), event)
    assert calls >= 1
    assert not (nonreg_dir / "state.json").exists()
    monkeypatch.undo()

    # Non-POSIX (Windows) lstat branch
    reg_file = tmp_path / "not_a_dir.txt"
    reg_file.write_text("hi", encoding="utf-8")
    monkeypatch.setattr(mod.os, "name", "nt")
    assert mod._verify_and_harden_dir(str(target_dir), 0o700) is True
    assert mod._verify_and_harden_dir(str(reg_file), 0o700) is False
    monkeypatch.undo()


def test_run_hook_lock_fcntl_and_msvcrt_parity(monkeypatch: pytest.MonkeyPatch):
    mod = _load_run_hook_module()

    class FakeFcntl:
        LOCK_EX = 2
        LOCK_NB = 4
        LOCK_UN = 8

        def __init__(self, exc: Exception | None = None):
            self.exc = exc
            self.calls: list[tuple[int, int]] = []

        def flock(self, fd, flags):
            self.calls.append((fd, flags))
            if self.exc is not None:
                raise self.exc

    ok_fcntl = FakeFcntl()
    monkeypatch.setattr(mod, "fcntl", ok_fcntl)
    assert mod._try_lock(5) is True
    mod._unlock(5)
    assert ok_fcntl.calls == [(5, FakeFcntl.LOCK_EX | FakeFcntl.LOCK_NB), (5, FakeFcntl.LOCK_UN)]

    monkeypatch.setattr(mod, "fcntl", FakeFcntl(BlockingIOError()))
    assert mod._try_lock(5) is False

    monkeypatch.setattr(mod, "fcntl", FakeFcntl(OSError(errno.EACCES, "busy")))
    assert mod._try_lock(5) is False

    monkeypatch.setattr(mod, "fcntl", FakeFcntl(OSError(errno.EBADF, "bad fd")))
    with pytest.raises(OSError) as bad_fcntl:
        mod._try_lock(5)
    assert bad_fcntl.value.errno == errno.EBADF

    # msvcrt lock/unlock/error branches
    calls: list[tuple[int, int, int]] = []

    class FakeMsvcrt:
        LK_NBLCK = 1
        LK_UNLCK = 2

        def __init__(self, exc: Exception | None = None):
            self.exc = exc

        def locking(self, fd, mode, nbytes):
            calls.append((fd, mode, nbytes))
            if self.exc is not None:
                raise self.exc

    monkeypatch.setattr(mod, "fcntl", None)
    monkeypatch.setattr(mod.os, "lseek", lambda _fd, _pos, _how: 0)

    monkeypatch.setattr(mod, "msvcrt", FakeMsvcrt())
    assert mod._try_lock(7) is True
    mod._unlock(7)
    assert calls == [(7, FakeMsvcrt.LK_NBLCK, 1), (7, FakeMsvcrt.LK_UNLCK, 1)]

    monkeypatch.setattr(mod, "msvcrt", FakeMsvcrt(OSError(errno.EACCES, "locked")))
    assert mod._try_lock(7) is False

    monkeypatch.setattr(mod, "msvcrt", FakeMsvcrt(OSError(errno.EBADF, "bad fd")))
    with pytest.raises(OSError) as bad_msvcrt:
        mod._try_lock(7)
    assert bad_msvcrt.value.errno == errno.EBADF


def test_run_hook_macos_symlink_exemption_verifies_private_target(
    monkeypatch: pytest.MonkeyPatch,
):
    mod = _load_run_hook_module()

    monkeypatch.setattr(mod.sys, "platform", "linux")
    assert mod._is_allowed_macos_symlink("/var") is False

    monkeypatch.setattr(mod.sys, "platform", "darwin")
    monkeypatch.setattr(
        mod.os.path,
        "realpath",
        lambda p: {
            "/var": "/private/var",
            "/etc": "/evil/etc",
            "/" + "tmp": "/private/" + "tmp",
        }.get(p, p),
    )
    assert mod._is_allowed_macos_symlink("/var") is True
    assert mod._is_allowed_macos_symlink("/" + "tmp") is True
    assert mod._is_allowed_macos_symlink("/etc") is False
    assert mod._is_allowed_macos_symlink("/custom") is False

    monkeypatch.setattr(
        mod.os.path,
        "realpath",
        lambda _p: (_ for _ in ()).throw(OSError("realpath failed")),
    )
    assert mod._is_allowed_macos_symlink("/var") is False


def test_run_hook_read_reg_loops_on_partial_os_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mod = _load_run_hook_module()
    target = tmp_path / "state.json"
    payload = '{"petId": "kitsune", "state": "idle"}'
    target.write_text(payload, encoding="utf-8")

    real_read = os.read
    read_calls = 0

    def _partial_read(fd: int, size: int) -> bytes:
        nonlocal read_calls
        read_calls += 1
        return real_read(fd, min(size, 3))

    monkeypatch.setattr(mod.os, "read", _partial_read)
    assert mod._read_reg(str(target), 64) == payload
    assert read_calls > 1
    assert mod._read_reg(str(target), len(payload) - 1) is None


def test_run_hook_write_state_loops_on_partial_os_write_and_cleans_up_on_zero_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mod = _load_run_hook_module()
    data_dir = tmp_path / "partial_write"
    event = {
        "state": "coding",
        "message": "Coding...",
        "agentBusy": True,
        "source": "hook:PreToolUse",
        "trigger": "PreToolUse:edit_file",
    }

    real_write = os.write
    write_calls = 0

    def _partial_write(fd: int, buf: bytes) -> int:
        nonlocal write_calls
        write_calls += 1
        return real_write(fd, buf[:7])

    monkeypatch.setattr(mod.os, "write", _partial_write)
    mod._write_state(str(data_dir), event)
    assert write_calls > 1
    snap = load_state_snapshot(data_dir / "state.json")
    assert snap is not None
    assert snap.state == PetState.CODING
    assert snap.trigger == "PreToolUse:edit_file"

    # Zero-return os.write must raise OSError and clean up temp files cleanly.
    zero_dir = tmp_path / "zero_write"
    monkeypatch.setattr(mod.os, "write", lambda _fd, _buf: 0)
    with pytest.raises(OSError, match="short write"):
        mod._write_state(str(zero_dir), event)
    assert list(zero_dir.glob(".state-*.tmp")) == []
    assert not (zero_dir / "state.json").exists()


def _start_tcp_responder(handler):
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


def test_run_hook_caps_fast_streaming_response_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def _stream_handler(conn: socket.socket, stop_event: threading.Event) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\n")
        chunk = b"x" * 4096
        for _ in range(1000):
            if stop_event.is_set():
                break
            conn.sendall(chunk)
            time.sleep(0.002)

    port, accepted, close_server = _start_tcp_responder(_stream_handler)
    try:
        mod = _load_run_hook_module()
        data_dir = tmp_path / "stream_data"
        monkeypatch.setenv("DESKPET_DATA_DIR", str(data_dir))
        monkeypatch.setattr(mod.sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}'))

        start = time.monotonic()
        rc = mod.main(["--port", str(port)])
        elapsed = time.monotonic() - start

        assert rc == 0
        assert accepted.is_set()
        assert elapsed < 0.8
        snap = load_state_snapshot(data_dir / "state.json")
        assert snap is not None
        assert snap.state == PetState.REVIEW
    finally:
        close_server()


def test_run_hook_enforces_monotonic_deadline_against_trickling_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def _trickle_handler(conn: socket.socket, stop_event: threading.Event) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        for _ in range(40):
            if stop_event.is_set():
                break
            conn.sendall(b"a")
            time.sleep(0.05)

    port, accepted, close_server = _start_tcp_responder(_trickle_handler)
    try:
        mod = _load_run_hook_module()
        data_dir = tmp_path / "trickle_data"
        monkeypatch.setenv("DESKPET_DATA_DIR", str(data_dir))
        monkeypatch.setattr(mod.sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}'))

        start = time.monotonic()
        rc = mod.main(["--port", str(port)])
        elapsed = time.monotonic() - start

        assert rc == 0
        assert accepted.is_set()
        assert elapsed < 0.8
        snap = load_state_snapshot(data_dir / "state.json")
        assert snap is not None
        assert snap.state == PetState.REVIEW
    finally:
        close_server()


def test_run_hook_main_posts_to_live_bridge_with_bearer_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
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
        mod = _load_run_hook_module()
        monkeypatch.setenv("DESKPET_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(
            mod.sys,
            "stdin",
            io.StringIO('{"hookEventName": "PreToolUse", "toolName": "run_command"}'),
        )
        assert mod.main(["--port", str(server.port)]) == 0
        assert received == [(PetState.CODING, "Running...", True, "PreToolUse:run_command")]
        snap = load_state_snapshot(state_file)
        assert snap is not None
        assert snap.state == PetState.CODING
    finally:
        server.stop()
