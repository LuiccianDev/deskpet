import errno
import importlib.util
import io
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
from deskpet.fs_safety import advisory_file_lock
from deskpet.hooks import StateSnapshot, load_state_snapshot, save_state_snapshot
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


def test_run_hook_skips_state_write_on_lock_timeout_and_still_notifies_bridge_within_budget(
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

    received: list[bytes] = []
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def _serve_once() -> None:
        server.settimeout(2.0)
        try:
            conn, _addr = server.accept()
            with conn:
                received.append(conn.recv(4096))
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
        except OSError:
            pass
        finally:
            server.close()

    server_thread = threading.Thread(target=_serve_once, daemon=True)
    server_thread.start()

    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(target=_hold_state_lock_worker, args=(str(lock_path), ready, release))
    holder.start()
    try:
        assert ready.wait(timeout=5.0)
        mod = _load_run_hook_module()
        monkeypatch.setenv("DESKPET_DATA_DIR", str(data_dir))
        monkeypatch.setattr(
            mod.sys,
            "stdin",
            io.StringIO('{"hook_event_name": "PreToolUse", "tool_name": "run_command"}'),
        )
        start = time.monotonic()
        rc = mod.main(["--port", str(port)])
        elapsed = time.monotonic() - start
        assert rc == 0
        assert elapsed < 0.2
    finally:
        release.set()
        holder.join(timeout=5.0)
        server_thread.join(timeout=2.0)
        assert holder.exitcode == 0

    assert received
    assert b"POST /event HTTP/1.1" in received[0]
    snap = load_state_snapshot(state_path)
    assert snap is not None
    assert snap.state == PetState.IDLE
    assert snap.pet_id == "neko-chan"


def test_run_hook_rejects_symlink_and_junction_state_dir_and_lock_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mod = _load_run_hook_module()

    real_dir = tmp_path / "real_dir"
    real_dir.mkdir(mode=0o755)
    if os.name == "posix":
        os.chmod(real_dir, 0o755)  # noqa: S103 - verify symlink target permissions stay untouched
    real_state = real_dir / "state.json"
    real_state.write_text('{"state": "idle", "petId": "keep-me"}', encoding="utf-8")

    sym_dir = tmp_path / "sym_dir"
    try:
        os.symlink(real_dir, sym_dir, target_is_directory=True)
    except OSError:
        sym_dir = None

    if sym_dir is not None:
        env = os.environ.copy()
        env["DESKPET_DATA_DIR"] = str(sym_dir)
        res = subprocess.run(
            [sys.executable, "-S", str(RUN_HOOK_SCRIPT), "--port", "1"],
            input=b'{"hook_event_name": "PreToolUse", "tool_name": "run_command"}',
            env=env,
            capture_output=True,
            check=False,
        )
        assert res.returncode == 0
        if os.name == "posix":
            assert stat.S_IMODE(real_dir.stat().st_mode) == 0o755
        assert real_state.read_text(encoding="utf-8") == '{"state": "idle", "petId": "keep-me"}'

    # Symlinked .state.lock file
    data_dir = tmp_path / "data_with_sym_lock"
    data_dir.mkdir()
    state_file = data_dir / "state.json"
    state_file.write_text('{"state": "idle", "petId": "keep-me"}', encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched", encoding="utf-8")
    sym_lock = data_dir / hooks.STATE_LOCK_FILENAME
    try:
        os.symlink(outside, sym_lock)
    except OSError:
        sym_lock = None

    if sym_lock is not None:
        env = os.environ.copy()
        env["DESKPET_DATA_DIR"] = str(data_dir)
        res = subprocess.run(
            [sys.executable, "-S", str(RUN_HOOK_SCRIPT), "--port", "1"],
            input=b'{"hook_event_name": "PreToolUse", "tool_name": "run_command"}',
            env=env,
            capture_output=True,
            check=False,
        )
        assert res.returncode == 0
        assert outside.read_text(encoding="utf-8") == "untouched"
        assert state_file.read_text(encoding="utf-8") == '{"state": "idle", "petId": "keep-me"}'

    # Mocked Windows junction detection on both state_dir and .state.lock
    junction_dir = tmp_path / "junction_dir"
    junction_dir.mkdir()
    monkeypatch.setattr(
        mod.os.path,
        "isjunction",
        lambda p: os.path.abspath(p) == str(junction_dir),
        raising=False,
    )
    with pytest.raises(OSError) as dir_exc:
        mod._ensure_private_dir(str(junction_dir))
    assert dir_exc.value.errno == errno.ELOOP
    monkeypatch.setenv("DESKPET_DATA_DIR", str(junction_dir))
    monkeypatch.setattr(
        mod.sys,
        "stdin",
        io.StringIO('{"hook_event_name": "Stop"}'),
    )
    assert mod.main(["--port", "1"]) == 0
    assert not (junction_dir / "state.json").exists()

    j_lock_dir = tmp_path / "j_lock_dir"
    j_lock_dir.mkdir()
    j_lock_path = j_lock_dir / hooks.STATE_LOCK_FILENAME
    monkeypatch.setattr(
        mod.os.path,
        "isjunction",
        lambda p: os.path.abspath(p) == str(j_lock_path),
        raising=False,
    )
    with pytest.raises(OSError) as lock_exc:
        mod._acquire_state_lock(str(j_lock_path))
    assert lock_exc.value.errno == errno.ELOOP


def test_run_hook_hardens_directory_via_fchmod_and_handles_non_dir_and_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mod = _load_run_hook_module()

    target_dir = tmp_path / "hardened"
    target_dir.mkdir(mode=0o755)
    if os.name == "posix":
        os.chmod(target_dir, 0o755)  # noqa: S103 - intentionally permissive before tightening check

    event = mod.map_hook_payload({"hook_event_name": "Stop"})
    assert event is not None
    mod._write_state(str(target_dir), event)

    if os.name == "posix":
        assert stat.S_IMODE(target_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((target_dir / hooks.STATE_LOCK_FILENAME).stat().st_mode) == 0o600

    # Non-directory fstat check on POSIX
    if os.name == "posix":
        monkeypatch.setattr(
            mod.os,
            "fstat",
            lambda _fd: SimpleNamespace(st_mode=stat.S_IFREG | 0o600),
        )
        with pytest.raises(NotADirectoryError):
            mod._verify_and_harden_dir(str(target_dir), 0o700)
        monkeypatch.undo()

    # Non-regular lock file guard
    lock_file = target_dir / hooks.STATE_LOCK_FILENAME
    monkeypatch.setattr(
        mod.os,
        "fstat",
        lambda _fd: SimpleNamespace(st_mode=stat.S_IFIFO | 0o600),
    )
    with pytest.raises(OSError) as nonreg_exc:
        mod._acquire_state_lock(str(lock_file))
    assert nonreg_exc.value.errno == errno.EINVAL
    monkeypatch.undo()

    # Non-POSIX (Windows) lstat branch
    reg_file = tmp_path / "not_a_dir.txt"
    reg_file.write_text("hi", encoding="utf-8")
    monkeypatch.setattr(mod.os, "name", "nt")
    mod._verify_and_harden_dir(str(target_dir), 0o700)
    with pytest.raises(NotADirectoryError):
        mod._verify_and_harden_dir(str(reg_file), 0o700)
    monkeypatch.undo()

    # macOS allowed system symlink helper
    monkeypatch.setattr(mod.sys, "platform", "darwin")
    monkeypatch.setattr(
        mod.os.path,
        "realpath",
        lambda p: "/private/var" if p == "/var" else p,
    )
    assert mod._is_allowed_system_symlink("/var") is True
    assert mod._is_allowed_system_symlink("/custom") is False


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
    assert mod._try_acquire_fd_lock(5) is True
    mod._release_fd_lock(5)
    assert ok_fcntl.calls == [(5, FakeFcntl.LOCK_EX | FakeFcntl.LOCK_NB), (5, FakeFcntl.LOCK_UN)]

    monkeypatch.setattr(mod, "fcntl", FakeFcntl(BlockingIOError()))
    assert mod._try_acquire_fd_lock(5) is False

    monkeypatch.setattr(mod, "fcntl", FakeFcntl(OSError(errno.EACCES, "busy")))
    assert mod._try_acquire_fd_lock(5) is False

    monkeypatch.setattr(mod, "fcntl", FakeFcntl(OSError(errno.EBADF, "bad fd")))
    with pytest.raises(OSError) as bad_fcntl:
        mod._try_acquire_fd_lock(5)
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
    assert mod._try_acquire_fd_lock(7) is True
    mod._release_fd_lock(7)
    assert calls == [(7, FakeMsvcrt.LK_NBLCK, 1), (7, FakeMsvcrt.LK_UNLCK, 1)]

    monkeypatch.setattr(mod, "msvcrt", FakeMsvcrt(OSError(errno.EACCES, "locked")))
    assert mod._try_acquire_fd_lock(7) is False

    monkeypatch.setattr(mod, "msvcrt", FakeMsvcrt(OSError(errno.EBADF, "bad fd")))
    with pytest.raises(OSError) as bad_msvcrt:
        mod._try_acquire_fd_lock(7)
    assert bad_msvcrt.value.errno == errno.EBADF
