import socket
import threading
from pathlib import Path

from deskpet.bridge import BridgeCallbacks, BridgeServer
from deskpet.hooks import (
    StateSnapshot,
    dispatch_hook_stdin,
    load_state_snapshot,
    map_hook_payload,
    resolve_bridge_port,
    save_state_snapshot,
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


def test_dispatch_hook_stdin_bypasses_environment_proxies(monkeypatch, tmp_path: Path):
    received = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy)),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0)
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
            state_file=tmp_path / "state.json",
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
