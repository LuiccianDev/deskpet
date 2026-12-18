import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

from deskpet.behavior import PetController
from deskpet.bridge import (
    MAX_HEALTH_RESPONSE_BYTES,
    BridgeCallbacks,
    BridgeServer,
    JsonHTTPHandler,
    LoopbackHTTPServer,
    post_bridge,
    probe_bridge,
)
from deskpet.hooks import MAX_MESSAGE_LEN, MAX_TRIGGER_LEN
from deskpet.models import PetState


def test_autonomous_mood_pauses_while_agent_busy_and_expires_on_timeout():
    now = 100.0
    ctrl = PetController(auto_life=True, clock=lambda: now, busy_timeout_s=60.0)
    ctrl.apply_external_event(PetState.CODING, "Editing...", agent_busy=True)
    assert ctrl.agent_busy is True
    assert ctrl.pick_autonomous_mood() is None

    now = 165.0
    chosen = ctrl.pick_autonomous_mood()
    assert chosen is not None
    assert ctrl.agent_busy is False

    ctrl.apply_external_event(PetState.CODING, "Editing...", agent_busy=True)
    ctrl.set_manual_state(PetState.IDLE)
    assert ctrl.agent_busy is False


def test_bridge_event_character_and_health_endpoints():
    received = []
    selected = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy)),
        on_character=lambda pid: (selected.append(pid) or True) if pid == "kitsune" else False,
        get_status=lambda: {"ok": True, "petId": "ryu-chan", "state": "idle"},
    )
    server = BridgeServer(cb, port=0)
    assert server.start() is True
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.port}/health", timeout=2) as hresp:
            assert hresp.status == 200
            assert json.loads(hresp.read().decode("utf-8"))["petId"] == "ryu-chan"

        req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/event",
            data=json.dumps({"state": "coding", "message": "Hi", "agentBusy": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            assert resp.status == 200
        assert received == [(PetState.CODING, "Hi", True)]

        creq = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/character",
            data=json.dumps({"petId": "kitsune"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(creq, timeout=2) as cresp:
            assert cresp.status == 200
        assert selected == ["kitsune"]

        bad_char = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/character",
            data=json.dumps({"petId": "unknown"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_char, timeout=2)
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        server.stop()


def test_bridge_rejects_oversized_invalid_and_csrf_requests():
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0)
    assert server.start() is True
    try:
        big_req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/event",
            data=b"x" * 20000,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(big_req, timeout=2)
            raise AssertionError("expected 413")
        except urllib.error.HTTPError as exc:
            assert exc.code == 413

        csrf_req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/event",
            data=json.dumps({"state": "coding"}).encode(),
            headers={"Content-Type": "text/plain", "Origin": "https://evil.example"},
            method="POST",
        )
        try:
            urllib.request.urlopen(csrf_req, timeout=2)
            raise AssertionError("expected 403")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403

        ct_req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/event",
            data=json.dumps({"state": "coding"}).encode(),
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        try:
            urllib.request.urlopen(ct_req, timeout=2)
            raise AssertionError("expected 415")
        except urllib.error.HTTPError as exc:
            assert exc.code == 415
    finally:
        server.stop()


def test_bridge_handles_port_in_use_and_out_of_range_gracefully():
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    assert BridgeServer(cb, port=-1).start() is False
    first = BridgeServer(cb, port=0)
    assert first.start() is True
    try:
        second = BridgeServer(cb, port=first.port)
        assert second.start() is False
    finally:
        first.stop()


def test_bridge_shutdown_endpoint_invokes_on_quit_and_enforces_json():
    quit_calls = []
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
        on_quit=lambda: quit_calls.append(True),
    )
    server = BridgeServer(cb, port=0)
    assert server.start() is True
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {"ok": True}
        assert quit_calls == [True]

        bad_ct = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/shutdown",
            data=b"{}",
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_ct, timeout=2)
            raise AssertionError("expected 415")
        except urllib.error.HTTPError as exc:
            assert exc.code == 415
    finally:
        server.stop()


def test_bridge_event_sanitizes_and_caps_message_and_trigger():
    received = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy, "")),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
        on_trigger_event=lambda st, msg, busy, trig: received.append((st, msg, busy, trig)),
    )
    server = BridgeServer(cb, port=0)
    assert server.start() is True
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/event",
            data=json.dumps(
                {
                    "state": "coding",
                    "message": "\x1b[31mhi\x00\r\n" + ("m" * 300) + "\x1b[0m",
                    "agentBusy": True,
                    "trigger": "PreToolUse:\x1b[32m\x00\r\n" + ("t" * 300),
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            assert resp.status == 200
        assert len(received) == 1
        st, msg, busy, trig = received[0]
        assert st == PetState.CODING
        assert busy is True
        assert len(msg) == MAX_MESSAGE_LEN
        assert msg.startswith("him")
        assert "\x00" not in msg and "\r" not in msg and "\n" not in msg and "\x1b" not in msg
        assert len(trig) == MAX_TRIGGER_LEN
        assert trig.startswith("PreToolUse:t")
        assert "\x00" not in trig and "\r" not in trig and "\n" not in trig and "\x1b" not in trig
    finally:
        server.stop()


def test_stalled_content_length_request_times_out_cleanly(monkeypatch):
    monkeypatch.setattr(JsonHTTPHandler, "timeout", 0.15)
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0)
    assert server.start() is True
    try:
        # 1) Stalled body during _read_json_object
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", server.port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(
                b"POST /event HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 64\r\n\r\n"
                b'{"state":'
            )
            assert sock.recv(4096) == b""
        assert time.monotonic() - t0 < 1.5

        # 2) Stalled body during _drain_bounded_body on rejected request
        t1 = time.monotonic()
        with socket.create_connection(("127.0.0.1", server.port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(
                b"POST /event HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: text/plain\r\n"
                b"Content-Length: 64\r\n\r\n"
                b"partial"
            )
            assert sock.recv(4096) == b""
        assert time.monotonic() - t1 < 1.5

        # Accept loop remains healthy after timed-out requests
        assert probe_bridge(server.port, timeout_s=1.0) == {"ok": True}
    finally:
        server.stop()


def test_loopback_server_enforces_worker_limit_and_releases_slots():
    both_active = threading.Event()
    release_workers = threading.Event()
    active_lock = threading.Lock()
    active_count = 0

    class BlockingHandler(JsonHTTPHandler):
        def do_GET(self) -> None:
            nonlocal active_count
            if self.path == "/block":
                with active_lock:
                    active_count += 1
                    if active_count == 2:
                        both_active.set()
                release_workers.wait(timeout=3.0)
            self._send_json(200, {"ok": True})

    server = LoopbackHTTPServer(("127.0.0.1", 0), BlockingHandler, max_workers=2)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        results: list[int] = []

        def _call_block() -> None:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/block", timeout=3.0) as resp:
                results.append(resp.status)

        t1 = threading.Thread(target=_call_block)
        t2 = threading.Thread(target=_call_block)
        t1.start()
        t2.start()
        assert both_active.wait(timeout=2.0) is True

        # 3rd concurrent request should be rejected cleanly without blocking
        assert probe_bridge(port, timeout_s=0.5) is None

        release_workers.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        assert results == [200, 200]

        # Worker slots are released and subsequent requests succeed
        assert probe_bridge(port, timeout_s=1.0) == {"ok": True}
    finally:
        release_workers.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_loopback_server_releases_slot_when_thread_start_fails(monkeypatch):
    server = LoopbackHTTPServer(("127.0.0.1", 0), JsonHTTPHandler, max_workers=1)
    client_sock, server_sock = socket.socketpair()
    try:

        def _boom(_self) -> None:
            raise RuntimeError("thread start failed")

        monkeypatch.setattr(threading.Thread, "start", _boom)
        with pytest.raises(RuntimeError, match="thread start failed"):
            server.process_request(server_sock, ("127.0.0.1", 12345))

        # Slot must have been released on Thread.start() failure
        assert server._worker_slots.acquire(blocking=False) is True
        server._worker_slots.release()
    finally:
        client_sock.close()
        server_sock.close()
        server.server_close()


def test_probe_bridge_rejects_oversized_and_non_dict_health_payloads():
    mode = {"value": "oversized"}

    class CustomHealthHandler(JsonHTTPHandler):
        def do_GET(self) -> None:
            if mode["value"] == "oversized":
                body = json.dumps({"pad": "a" * (MAX_HEALTH_RESPONSE_BYTES + 1024)}).encode("utf-8")
            elif mode["value"] == "list":
                body = b'["not", "a", "dict"]'
            else:
                body = b'{"ok": true}'
            self._send_bytes(200, "application/json", body)

    server = LoopbackHTTPServer(("127.0.0.1", 0), CustomHealthHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert probe_bridge(port, timeout_s=1.0) is None

        mode["value"] = "list"
        assert probe_bridge(port, timeout_s=1.0) is None

        mode["value"] = "ok"
        assert probe_bridge(port, timeout_s=1.0) == {"ok": True}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_bridge_clients_bypass_environment_proxies(monkeypatch):
    received = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy)),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True, "state": "idle"},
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

        assert probe_bridge(server.port, timeout_s=1.0) == {"ok": True, "state": "idle"}
        assert post_bridge(
            server.port,
            "/event",
            {"state": "coding", "message": "Direct", "agentBusy": True},
            timeout_s=1.0,
        )
        assert received == [(PetState.CODING, "Direct", True)]
        assert proxy_hits == []
    finally:
        stop_proxy.set()
        proxy_sock.close()
        proxy_thread.join(timeout=2.0)
        server.stop()
