import importlib.util
import io
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from deskpet.hooks import load_state_snapshot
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
