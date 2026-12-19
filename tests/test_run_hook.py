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

import pytest

from deskpet.bridge import BridgeCallbacks, BridgeServer
from deskpet.fs_safety import advisory_file_lock
from deskpet.hooks import default_bridge_token_file, load_state_snapshot
from deskpet.models import PetState

RUN_HOOK_SCRIPT = Path(__file__).resolve().parents[1] / "plugin" / "scripts" / "run_hook.py"


def _hold_state_lock_worker(lock_path_str: str, ready_event, release_event) -> None:
    with advisory_file_lock(Path(lock_path_str), timeout_s=2.0):
        ready_event.set()
        release_event.wait(timeout=5.0)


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
    import socket
    import threading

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

