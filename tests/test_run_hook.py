import importlib.util
import io
import os
import runpy
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from deskpet.bridge import BridgeCallbacks, BridgeServer
from deskpet.hooks import default_bridge_token_file, load_state_snapshot
from deskpet.models import PetState

RUN_HOOK_SCRIPT = Path(__file__).resolve().parents[1] / "plugin" / "scripts" / "run_hook.py"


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
