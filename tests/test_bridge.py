import json
import os
import socket
import stat
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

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


def _raw_http_request(port: int, raw: bytes) -> tuple[int, dict[str, str], bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
        sock.sendall(raw)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
    response = b"".join(chunks)
    header_blob, _, body = response.partition(b"\r\n\r\n")
    lines = header_blob.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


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


def test_bridge_event_character_and_health_endpoints(tmp_path: Path):
    received = []
    selected = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy)),
        on_character=lambda pid: (selected.append(pid) or True) if pid == "kitsune" else False,
        get_status=lambda: {"ok": True, "petId": "ryu-chan", "state": "idle"},
    )
    token_file = tmp_path / "bridge.token"
    server = BridgeServer(cb, port=0, token_file=token_file)
    assert server.start() is True
    try:
        assert server.token is not None
        assert len(server.token) >= 32
        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {server.token}",
        }

        with urllib.request.urlopen(f"http://127.0.0.1:{server.port}/health", timeout=2) as hresp:
            assert hresp.status == 200
            health = json.loads(hresp.read().decode("utf-8"))
            assert health["petId"] == "ryu-chan"
            assert health["service"] == "deskpet"
            assert hresp.headers["X-Content-Type-Options"] == "nosniff"
            assert hresp.headers["Referrer-Policy"] == "no-referrer"
            assert hresp.headers["X-Frame-Options"] == "DENY"
            assert "default-src 'none'" in hresp.headers["Content-Security-Policy"]

        req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/event",
            data=json.dumps({"state": "coding", "message": "Hi", "agentBusy": True}).encode(),
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            assert resp.status == 200
        assert received == [(PetState.CODING, "Hi", True)]

        creq = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/character",
            data=json.dumps({"petId": "kitsune"}).encode(),
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(creq, timeout=2) as cresp:
            assert cresp.status == 200
        assert selected == ["kitsune"]

        bad_char = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/character",
            data=json.dumps({"petId": "unknown"}).encode(),
            headers=auth_headers,
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_char, timeout=2)  # noqa: S310 - loopback HTTP
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        server.stop()


def test_bridge_rejects_oversized_invalid_and_csrf_requests(tmp_path: Path):
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        assert server.token is not None
        big_req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/event",
            data=b"x" * 20000,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {server.token}",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(big_req, timeout=2)  # noqa: S310 - loopback HTTP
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
            urllib.request.urlopen(csrf_req, timeout=2)  # noqa: S310 - loopback HTTP
            raise AssertionError("expected 403")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403

        ct_req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/event",
            data=json.dumps({"state": "coding"}).encode(),
            headers={
                "Content-Type": "text/plain",
                "Authorization": f"Bearer {server.token}",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(ct_req, timeout=2)  # noqa: S310 - loopback HTTP
            raise AssertionError("expected 415")
        except urllib.error.HTTPError as exc:
            assert exc.code == 415
    finally:
        server.stop()


def test_bridge_handles_port_in_use_and_out_of_range_gracefully(tmp_path: Path):
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    assert BridgeServer(cb, port=-1, token_file=tmp_path / "bad.token").start() is False
    first = BridgeServer(cb, port=0, token_file=tmp_path / "first.token")
    assert first.start() is True
    try:
        second = BridgeServer(cb, port=first.port, token_file=tmp_path / "second.token")
        assert second.start() is False
        assert not (tmp_path / "second.token").exists()
    finally:
        first.stop()


def test_bridge_shutdown_endpoint_invokes_on_quit_and_enforces_json(tmp_path: Path):
    quit_calls = []
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
        on_quit=lambda: quit_calls.append(True),
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        assert server.token is not None
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/shutdown",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {server.token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {"ok": True}
        assert quit_calls == [True]

        bad_ct = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/shutdown",
            data=b"{}",
            headers={
                "Content-Type": "text/plain",
                "Authorization": f"Bearer {server.token}",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_ct, timeout=2)  # noqa: S310 - loopback HTTP
            raise AssertionError("expected 415")
        except urllib.error.HTTPError as exc:
            assert exc.code == 415
    finally:
        server.stop()


def test_bridge_event_sanitizes_and_caps_message_and_trigger(tmp_path: Path):
    received = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy, "")),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
        on_trigger_event=lambda st, msg, busy, trig: received.append((st, msg, busy, trig)),
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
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
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {server.token}",
            },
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


def test_stalled_content_length_request_times_out_cleanly(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(JsonHTTPHandler, "timeout", 0.15)
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        # 1) Stalled body during _read_json_object
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", server.port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(
                (
                    f"POST /event HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{server.port}\r\n"
                    f"Authorization: Bearer {server.token}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: 64\r\n\r\n"
                    f'{{"state":'
                ).encode("ascii")
            )
            assert sock.recv(4096) == b""
        assert time.monotonic() - t0 < 1.5

        # 2) Stalled body during _drain_bounded_body on rejected request
        t1 = time.monotonic()
        with socket.create_connection(("127.0.0.1", server.port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(
                (
                    f"POST /event HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{server.port}\r\n"
                    f"Authorization: Bearer {server.token}\r\n"
                    f"Content-Type: text/plain\r\n"
                    f"Content-Length: 64\r\n\r\n"
                    f"partial"
                ).encode("ascii")
            )
            assert sock.recv(4096) == b""
        assert time.monotonic() - t1 < 1.5

        # Accept loop remains healthy after timed-out requests
        assert probe_bridge(server.port, timeout_s=1.0) == {"ok": True, "service": "deskpet"}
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
            self._send_json(200, {"ok": True, "service": "deskpet"})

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
        assert probe_bridge(port, timeout_s=1.0) == {"ok": True, "service": "deskpet"}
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


def test_probe_bridge_rejects_oversized_non_dict_and_foreign_health_payloads():
    payload_bytes = {"body": b""}

    class CustomHealthHandler(JsonHTTPHandler):
        def do_GET(self) -> None:
            self._send_bytes(200, "application/json", payload_bytes["body"])

    server = LoopbackHTTPServer(("127.0.0.1", 0), CustomHealthHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        rejected_payloads = (
            json.dumps({"pad": "a" * (MAX_HEALTH_RESPONSE_BYTES + 1024)}).encode("utf-8"),
            b'["not", "a", "dict"]',
            b"{}",
            b'{"status": "healthy"}',
            b'{"ok": true}',
            b'{"ok": false, "service": "deskpet"}',
            b'{"ok": 1, "service": "deskpet"}',
            b'{"ok": true, "service": "other"}',
        )
        for body in rejected_payloads:
            payload_bytes["body"] = body
            assert probe_bridge(port, timeout_s=1.0) is None

        payload_bytes["body"] = b'{"ok": true, "service": "deskpet"}'
        assert probe_bridge(port, timeout_s=1.0) == {"ok": True, "service": "deskpet"}

        assert probe_bridge(0, timeout_s=0.1) is None
        assert probe_bridge(65536, timeout_s=0.1) is None
        assert probe_bridge(True, timeout_s=0.1) is None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_bridge_health_sets_default_service_without_mutating_callback_dict(tmp_path: Path):
    source_status = {"ok": True, "petId": "amber", "state": "idle"}
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: source_status,
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        assert probe_bridge(server.port, timeout_s=1.0) == {
            "ok": True,
            "petId": "amber",
            "state": "idle",
            "service": "deskpet",
        }
        assert "service" not in source_status
    finally:
        server.stop()


def test_bridge_clients_bypass_environment_proxies(monkeypatch, tmp_path: Path):
    received = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy)),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True, "state": "idle"},
    )
    token_file = tmp_path / "bridge.token"
    server = BridgeServer(cb, port=0, token_file=token_file)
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

        assert probe_bridge(server.port, timeout_s=1.0) == {
            "ok": True,
            "state": "idle",
            "service": "deskpet",
        }
        assert post_bridge(
            server.port,
            "/event",
            {"state": "coding", "message": "Direct", "agentBusy": True},
            timeout_s=1.0,
            token_file=token_file,
        )
        assert received == [(PetState.CODING, "Direct", True)]
        assert proxy_hits == []
    finally:
        stop_proxy.set()
        proxy_sock.close()
        proxy_thread.join(timeout=2.0)
        server.stop()


def test_bridge_requires_bearer_token_and_manages_token_file(tmp_path: Path):
    received = []
    quit_calls = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: received.append((st, msg, busy)),
        on_character=lambda _pid: True,
        get_status=lambda: {"ok": True},
        on_quit=lambda: quit_calls.append(True),
    )
    token_file = tmp_path / "bridge.token"
    server = BridgeServer(cb, port=0, token_file=token_file)
    assert server.start() is True
    try:
        assert token_file.is_file()
        assert token_file.read_text(encoding="utf-8").strip() == server.token
        if os.name != "nt":
            mode = stat.S_IMODE(token_file.stat().st_mode)
            assert mode == 0o600

        for endpoint, body in (
            ("/event", {"state": "coding"}),
            ("/character", {"petId": "amber"}),
            ("/shutdown", {}),
        ):
            unauth = urllib.request.Request(
                f"http://127.0.0.1:{server.port}{endpoint}",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(unauth, timeout=2)
                raise AssertionError(f"expected 401 on {endpoint}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 401

            wrong = urllib.request.Request(
                f"http://127.0.0.1:{server.port}{endpoint}",
                data=json.dumps(body).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer wrong-token",
                },
                method="POST",
            )
            try:
                urllib.request.urlopen(wrong, timeout=2)
                raise AssertionError(f"expected 401 on {endpoint} with wrong token")
            except urllib.error.HTTPError as exc:
                assert exc.code == 401

        assert received == []
        assert quit_calls == []
        assert post_bridge(server.port, "/event", {"state": "coding"}, token_file=token_file)
        assert received == [(PetState.CODING, "", False)]
    finally:
        server.stop()

    assert not token_file.exists()


def test_bridge_enforces_host_origin_port_and_fetch_metadata(tmp_path: Path):
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        assert server.token is not None
        wrong_port = server.port + 1 if server.port < 65535 else server.port - 1

        # Missing Host header -> 403
        status, _, _ = _raw_http_request(
            server.port,
            b"GET /health HTTP/1.1\r\nConnection: close\r\n\r\n",
        )
        assert status == 403

        # Wrong port in Host header -> 403
        bad_host = (
            f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{wrong_port}\r\nConnection: close\r\n\r\n"
        )
        status, _, _ = _raw_http_request(server.port, bad_host.encode())
        assert status == 403

        # Host without port (effective port 80 != bound port) -> 403
        status, _, _ = _raw_http_request(
            server.port,
            b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
        )
        assert status == 403

        # Cross-port loopback Origin -> 403
        status, _, _ = _raw_http_request(
            server.port,
            (
                f"POST /shutdown HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"Origin: http://127.0.0.1:{wrong_port}\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 2\r\n"
                f"Connection: close\r\n\r\n{{}}"
            ).encode(),
        )
        assert status == 403

        # Wrong scheme in Origin -> 403
        status, _, _ = _raw_http_request(
            server.port,
            (
                f"POST /shutdown HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"Origin: https://127.0.0.1:{server.port}\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 2\r\n"
                f"Connection: close\r\n\r\n{{}}"
            ).encode(),
        )
        assert status == 403

        # Sec-Fetch-Site: same-site -> 403
        status, _, _ = _raw_http_request(
            server.port,
            (
                f"POST /shutdown HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"Sec-Fetch-Site: same-site\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 2\r\n"
                f"Connection: close\r\n\r\n{{}}"
            ).encode(),
        )
        assert status == 403

        # Malformed IPv6 / port in Host header -> 403 JSON (never drops connection)
        for malformed_host in ("[invalid", "[::1", "127.0.0.1:notaport"):
            status, _, body = _raw_http_request(
                server.port,
                (
                    f"GET /health HTTP/1.1\r\nHost: {malformed_host}\r\nConnection: close\r\n\r\n"
                ).encode(),
            )
            assert status == 403
            assert json.loads(body.decode("utf-8")) == {"error": "Forbidden host"}

            status, _, body = _raw_http_request(
                server.port,
                (
                    f"POST /shutdown HTTP/1.1\r\n"
                    f"Host: {malformed_host}\r\n"
                    f"Authorization: Bearer {server.token}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: 2\r\n"
                    f"Connection: close\r\n\r\n{{}}"
                ).encode(),
            )
            assert status == 403
            assert json.loads(body.decode("utf-8")) == {"error": "Forbidden host"}

        # Malformed IPv6 / port in Origin header -> 403 JSON (drains body cleanly)
        for malformed_origin in (
            "http://[invalid",
            "http://[::1",
            "http://127.0.0.1:notaport",
        ):
            status, _, body = _raw_http_request(
                server.port,
                (
                    f"POST /shutdown HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{server.port}\r\n"
                    f"Origin: {malformed_origin}\r\n"
                    f"Authorization: Bearer {server.token}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: 2\r\n"
                    f"Connection: close\r\n\r\n{{}}"
                ).encode(),
            )
            assert status == 403
            assert json.loads(body.decode("utf-8")) == {"error": "Forbidden origin"}

        # Valid IPv6 loopback Host and Origin -> 200
        status, _, body = _raw_http_request(
            server.port,
            (
                f"GET /health HTTP/1.1\r\nHost: [::1]:{server.port}\r\nConnection: close\r\n\r\n"
            ).encode(),
        )
        assert status == 200
        assert json.loads(body.decode("utf-8"))["ok"] is True

        status, _, _ = _raw_http_request(
            server.port,
            (
                f"POST /shutdown HTTP/1.1\r\n"
                f"Host: [::1]:{server.port}\r\n"
                f"Origin: http://[::1]:{server.port}\r\n"
                f"Sec-Fetch-Site: same-origin\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 2\r\n"
                f"Connection: close\r\n\r\n{{}}"
            ).encode(),
        )
        assert status == 200

        # Exact bound-port Origin + Sec-Fetch-Site: same-origin + valid token -> 200
        status, headers, _ = _raw_http_request(
            server.port,
            (
                f"POST /shutdown HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"Origin: http://127.0.0.1:{server.port}\r\n"
                f"Sec-Fetch-Site: same-origin\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 2\r\n"
                f"Connection: close\r\n\r\n{{}}"
            ).encode(),
        )
        assert status == 200
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["referrer-policy"] == "no-referrer"
        assert headers["x-frame-options"] == "DENY"
        assert "default-src 'none'" in headers["content-security-policy"]
    finally:
        server.stop()

    # Non-strict loopback port mode (used by SidecarHandler behind an IDE proxy)
    class _RelaxedHandler(JsonHTTPHandler):
        strict_loopback_port = False

        def do_GET(self) -> None:
            if not self._verify_loopback_request():
                return
            self._send_json(200, {"ok": True})

        def do_POST(self) -> None:
            if self._read_json_object() is None:
                return
            self._send_json(200, {"ok": True})

    relaxed_server = LoopbackHTTPServer(("127.0.0.1", 0), _RelaxedHandler)
    relaxed_port = int(relaxed_server.server_address[1])
    relaxed_thread = threading.Thread(target=relaxed_server.serve_forever, daemon=True)
    relaxed_thread.start()
    try:
        proxy_port = relaxed_port + 1 if relaxed_port < 65535 else relaxed_port - 1

        for malformed_host in ("[invalid", "[::1", "127.0.0.1:notaport"):
            status, _, body = _raw_http_request(
                relaxed_port,
                (
                    f"GET /api/status HTTP/1.1\r\n"
                    f"Host: {malformed_host}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode(),
            )
            assert status == 403
            assert json.loads(body.decode("utf-8")) == {"error": "Forbidden host"}

        for malformed_origin in (
            "http://[invalid",
            "https://[::1",
            "http://127.0.0.1:notaport",
        ):
            status, _, body = _raw_http_request(
                relaxed_port,
                (
                    f"POST /api/event HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{proxy_port}\r\n"
                    f"Origin: {malformed_origin}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: 2\r\n"
                    f"Connection: close\r\n\r\n{{}}"
                ).encode(),
            )
            assert status == 403
            assert json.loads(body.decode("utf-8")) == {"error": "Forbidden origin"}

        # Valid IPv6 loopback Host and Origin on proxied port -> 200
        status, _, body = _raw_http_request(
            relaxed_port,
            (
                f"POST /api/event HTTP/1.1\r\n"
                f"Host: [::1]:{proxy_port}\r\n"
                f"Origin: http://[::1]:{proxy_port}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 2\r\n"
                f"Connection: close\r\n\r\n{{}}"
            ).encode(),
        )
        assert status == 200
        assert json.loads(body.decode("utf-8")) == {"ok": True}
    finally:
        relaxed_server.shutdown()
        relaxed_server.server_close()
        relaxed_thread.join(timeout=2.0)


def test_bridge_token_write_rejects_symlink_target_and_parent_with_eloop(tmp_path: Path):
    import errno

    from deskpet.bridge import _write_bridge_token

    target = tmp_path / "victim.txt"
    target.write_text("original-secret", encoding="utf-8")
    token_link = tmp_path / "bridge.token"
    try:
        os.symlink(target, token_link)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")

    with pytest.raises(OSError) as exc_info:
        _write_bridge_token(token_link, "new-token")
    assert exc_info.value.errno == errno.ELOOP
    assert token_link.is_symlink()
    assert target.read_text(encoding="utf-8") == "original-secret"

    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0, token_file=token_link)
    assert server.start() is False
    assert token_link.is_symlink()
    assert target.read_text(encoding="utf-8") == "original-secret"

    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_parent = tmp_path / "sym_parent"
    os.symlink(real_dir, sym_parent, target_is_directory=True)
    with pytest.raises(OSError) as parent_exc:
        _write_bridge_token(sym_parent / "bridge.token", "new-token")
    assert parent_exc.value.errno == errno.ELOOP
    assert not (real_dir / "bridge.token").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions check")
def test_bridge_token_write_enforces_0o700_dir_and_0o600_file_under_umask(tmp_path: Path):
    from deskpet.bridge import _write_bridge_token

    data_dir = tmp_path / ".deskpet"
    token_file = data_dir / "bridge.token"
    old_umask = os.umask(0o022)
    try:
        _write_bridge_token(token_file, "secret-token")
    finally:
        os.umask(old_umask)

    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600

    os.chmod(data_dir, 0o755)  # noqa: S103 - intentionally permissive before tightening check
    _write_bridge_token(token_file, "secret-token-2")
    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600


def test_remove_bridge_token_handles_fifo_symlink_and_oversized_promptly(tmp_path: Path):
    from deskpet.bridge import _remove_bridge_token
    from deskpet.hooks import MAX_BRIDGE_TOKEN_BYTES

    oversized = tmp_path / "oversized.token"
    oversized.write_text("a" * (MAX_BRIDGE_TOKEN_BYTES + 128), encoding="utf-8")
    _remove_bridge_token(oversized, "a" * (MAX_BRIDGE_TOKEN_BYTES + 128))
    assert oversized.exists()

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "bridge.token.fifo"
        os.mkfifo(fifo)
        start = time.monotonic()
        _remove_bridge_token(fifo, "expected")
        assert time.monotonic() - start < 1.0
        assert fifo.exists()

    foreign_dir = tmp_path / "foreign_token_dir"
    foreign_dir.mkdir()
    foreign_token = foreign_dir / "bridge.token"
    foreign_token.write_text("matching-secret-token", encoding="utf-8")
    sym_parent = tmp_path / "sym_token_parent"
    try:
        os.symlink(foreign_dir, sym_parent, target_is_directory=True)
    except OSError:
        sym_parent = None
    if sym_parent is not None:
        _remove_bridge_token(sym_parent / "bridge.token", "matching-secret-token")
        assert foreign_token.exists()
        assert foreign_token.read_text(encoding="utf-8") == "matching-secret-token"


def test_is_loopback_origin_defaults_https_to_443_and_respects_strict_mode():
    relaxed = object.__new__(JsonHTTPHandler)
    relaxed.strict_loopback_port = False

    assert relaxed._is_loopback_origin("https://localhost", expected_port=443) is True
    assert relaxed._is_loopback_origin("https://127.0.0.1", expected_port=443) is True
    assert relaxed._is_loopback_origin("https://[::1]", expected_port=443) is True
    assert relaxed._is_loopback_origin("https://localhost", expected_port=80) is False
    assert relaxed._is_loopback_origin("http://localhost", expected_port=80) is True
    assert relaxed._is_loopback_origin("http://localhost", expected_port=443) is False
    assert relaxed._is_loopback_origin("https://localhost:8443", expected_port=8443) is True

    strict = object.__new__(JsonHTTPHandler)
    strict.strict_loopback_port = True

    assert strict._is_loopback_origin("https://localhost", expected_port=443) is False
    assert strict._is_loopback_origin("https://localhost:8443", expected_port=8443) is False
    assert strict._is_loopback_origin("http://localhost", expected_port=80) is True
    assert strict._is_loopback_origin("http://127.0.0.1:47891", expected_port=47891) is True


def test_http_https_origin_default_port_for_relaxed_and_strict_handlers():
    class RelaxedHandler(JsonHTTPHandler):
        strict_loopback_port = False

        def do_GET(self) -> None:
            if not self._verify_loopback_request():
                return
            self._send_json(200, {"ok": True})

    class StrictHandler(JsonHTTPHandler):
        strict_loopback_port = True

        def do_GET(self) -> None:
            if not self._verify_loopback_request():
                return
            self._send_json(200, {"ok": True})

    relaxed_srv = LoopbackHTTPServer(("127.0.0.1", 0), RelaxedHandler)
    relaxed_port = relaxed_srv.server_address[1]
    relaxed_thread = threading.Thread(target=relaxed_srv.serve_forever, daemon=True)
    relaxed_thread.start()

    strict_srv = LoopbackHTTPServer(("127.0.0.1", 0), StrictHandler)
    strict_port = strict_srv.server_address[1]
    strict_thread = threading.Thread(target=strict_srv.serve_forever, daemon=True)
    strict_thread.start()
    try:
        # Relaxed proxy mode: Origin: https://localhost matches Host: localhost:443 -> 200
        status, _, body = _raw_http_request(
            relaxed_port,
            (
                b"GET /health HTTP/1.1\r\n"
                b"Host: localhost:443\r\n"
                b"Origin: https://localhost\r\n"
                b"Connection: close\r\n\r\n"
            ),
        )
        assert status == 200
        assert json.loads(body.decode("utf-8")) == {"ok": True}

        # Relaxed proxy mode: Origin: https://localhost does NOT match Host: localhost:80 -> 403
        status, _, _ = _raw_http_request(
            relaxed_port,
            (
                b"GET /health HTTP/1.1\r\n"
                b"Host: localhost:80\r\n"
                b"Origin: https://localhost\r\n"
                b"Connection: close\r\n\r\n"
            ),
        )
        assert status == 403

        # Strict mode: https origin is rejected even when port matches bound port -> 403
        status, _, _ = _raw_http_request(
            strict_port,
            (
                f"GET /health HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{strict_port}\r\n"
                f"Origin: https://127.0.0.1:{strict_port}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode(),
        )
        assert status == 403
    finally:
        relaxed_srv.shutdown()
        relaxed_srv.server_close()
        relaxed_thread.join(timeout=2.0)
        strict_srv.shutdown()
        strict_srv.server_close()
        strict_thread.join(timeout=2.0)


def test_bridge_rejects_chunked_and_dual_framed_post_requests(tmp_path: Path):
    events: list[tuple[PetState, str, bool]] = []
    quit_calls: list[bool] = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: events.append((st, msg, busy)),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
        on_quit=lambda: quit_calls.append(True),
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        assert server.token is not None

        def _chunk(payload: bytes) -> bytes:
            return f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n0\r\n\r\n"

        # 1) Chunked valid JSON POST /event -> 501, no callback
        valid_body = _chunk(b'{"state":"coding","message":"hi","agentBusy":true}')
        status, headers, body = _raw_http_request(
            server.port,
            (
                f"POST /event HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Transfer-Encoding: chunked\r\n\r\n"
            ).encode("ascii")
            + valid_body,
        )
        assert status == 501
        assert headers.get("connection") == "close"
        assert "error" in json.loads(body.decode("utf-8"))

        # 2) Chunked invalid JSON POST /event -> 501, no callback
        status, _, body = _raw_http_request(
            server.port,
            (
                f"POST /event HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Transfer-Encoding: chunked\r\n\r\n"
            ).encode("ascii")
            + _chunk(b"{not-json"),
        )
        assert status == 501
        assert "error" in json.loads(body.decode("utf-8"))

        # 3) Chunked valid and invalid JSON POST /shutdown -> 501, no on_quit
        for payload in (b"{}", b"{malformed"):
            status, _, body = _raw_http_request(
                server.port,
                (
                    f"POST /shutdown HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{server.port}\r\n"
                    f"Authorization: Bearer {server.token}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Transfer-Encoding: chunked\r\n\r\n"
                ).encode("ascii")
                + _chunk(payload),
            )
            assert status == 501
            assert "error" in json.loads(body.decode("utf-8"))

        # 4) Both Transfer-Encoding and Content-Length -> 400 immediately without draining
        t0 = time.monotonic()
        status, headers, body = _raw_http_request(
            server.port,
            (
                f"POST /shutdown HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Transfer-Encoding: chunked\r\n"
                f"Content-Length: 4096\r\n\r\n"
                f"2\r\n{{}}\r\n0\r\n\r\n"
            ).encode("ascii"),
        )
        assert time.monotonic() - t0 < 1.5
        assert status == 400
        assert headers.get("connection") == "close"
        assert "error" in json.loads(body.decode("utf-8"))

        assert events == []
        assert quit_calls == []

        # 5) Empty-body POST /shutdown without Transfer-Encoding or Content-Length still works
        status, _, body = _raw_http_request(
            server.port,
            (
                f"POST /shutdown HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii"),
        )
        assert status == 200
        assert json.loads(body.decode("utf-8")) == {"ok": True}
        assert quit_calls == [True]
    finally:
        server.stop()


def test_keep_alive_reuses_connection_and_worker_thread_with_tcp_nodelay():
    assert JsonHTTPHandler.protocol_version == "HTTP/1.1"
    assert JsonHTTPHandler.disable_nagle_algorithm is True
    assert LoopbackHTTPServer.allow_reuse_address is False
    assert LoopbackHTTPServer.daemon_threads is True
    assert LoopbackHTTPServer.block_on_close is False

    seen_clients: list[tuple[str, int]] = []
    seen_threads: list[int] = []
    seen_server_nodelay: list[int] = []

    class TrackingHandler(JsonHTTPHandler):
        def do_GET(self) -> None:
            if not self._verify_loopback_request():
                return
            seen_clients.append(self.client_address)
            seen_threads.append(threading.get_ident())
            seen_server_nodelay.append(
                self.connection.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)
            )
            self._send_json(200, {"ok": True, "service": "deskpet"})

        def do_POST(self) -> None:
            data = self._read_json_object()
            if data is None:
                return
            seen_clients.append(self.client_address)
            seen_threads.append(threading.get_ident())
            seen_server_nodelay.append(
                self.connection.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)
            )
            self._send_json(200, {"ok": True})

    server = LoopbackHTTPServer(("127.0.0.1", 0), TrackingHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        from deskpet.bridge import _PORT_CLIENTS

        for _ in range(10):
            assert probe_bridge(port, timeout_s=1.0) == {"ok": True, "service": "deskpet"}
            assert post_bridge(port, "/event", {"state": "coding"}, timeout_s=1.0, token="")

        assert len(seen_clients) == 20
        assert len(set(seen_clients)) == 1
        assert len(set(seen_threads)) == 1
        assert all(flag != 0 for flag in seen_server_nodelay)

        slot = _PORT_CLIENTS[port]
        assert slot.conn is not None
        assert slot.conn.sock is not None
        assert slot.conn.sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) != 0

        # Stop must not block on the idle keep-alive socket (timeout=5.0s)
        t0 = time.monotonic()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
        assert time.monotonic() - t0 < 1.5
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_persistent_client_reconnects_after_server_restart_and_idle_close(
    monkeypatch, tmp_path: Path
):
    from deskpet.bridge import _PORT_CLIENTS

    # 1) Server closes idle keep-alive socket on timeout -> client reconnects once automatically
    monkeypatch.setattr(JsonHTTPHandler, "timeout", 0.08)
    cb1 = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True, "generation": 1},
    )
    token_file_1 = tmp_path / "bridge1.token"
    server1 = BridgeServer(cb1, port=0, token_file=token_file_1)
    assert server1.start() is True
    port = server1.port
    try:
        assert probe_bridge(port, timeout_s=1.0) == {
            "ok": True,
            "service": "deskpet",
            "generation": 1,
        }
        first_conn = _PORT_CLIENTS[port].conn
        assert first_conn is not None

        # Wait for server idle timeout to close the keep-alive socket
        time.sleep(0.2)

        assert probe_bridge(port, timeout_s=1.0) == {
            "ok": True,
            "service": "deskpet",
            "generation": 1,
        }
        assert post_bridge(
            port,
            "/event",
            {"state": "coding"},
            timeout_s=1.0,
            token_file=token_file_1,
        )
        assert _PORT_CLIENTS[port].conn is not first_conn
    finally:
        server1.stop()

    # 2) Full server restart on the same port -> client reconnects once automatically
    monkeypatch.setattr(JsonHTTPHandler, "timeout", 5.0)
    from deskpet.bridge import _make_handler

    class RestartableServer(LoopbackHTTPServer):
        allow_reuse_address = True

    cb_gen1 = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True, "generation": 1},
    )
    cb_gen2 = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True, "generation": 2},
    )
    import secrets

    restart_token_1 = secrets.token_urlsafe(24)
    restart_token_2 = secrets.token_urlsafe(24)

    restart_s1 = RestartableServer(("127.0.0.1", 0), _make_handler(cb_gen1, restart_token_1))
    restart_port = restart_s1.server_address[1]
    restart_t1 = threading.Thread(target=restart_s1.serve_forever, daemon=True)
    restart_t1.start()
    try:
        assert probe_bridge(restart_port, timeout_s=1.0) == {
            "ok": True,
            "service": "deskpet",
            "generation": 1,
        }
        assert post_bridge(
            restart_port,
            "/event",
            {"state": "coding"},
            timeout_s=1.0,
            token=restart_token_1,
        )
        stale_conn = _PORT_CLIENTS[restart_port].conn
        assert stale_conn is not None
    finally:
        restart_s1.shutdown()
        restart_s1.server_close()
        restart_t1.join(timeout=2.0)

    restart_s2 = RestartableServer(
        ("127.0.0.1", restart_port), _make_handler(cb_gen2, restart_token_2)
    )
    restart_t2 = threading.Thread(target=restart_s2.serve_forever, daemon=True)
    restart_t2.start()
    try:
        assert probe_bridge(restart_port, timeout_s=1.0) == {
            "ok": True,
            "service": "deskpet",
            "generation": 2,
        }
        assert _PORT_CLIENTS[restart_port].conn is not stale_conn
        assert post_bridge(
            restart_port,
            "/event",
            {"state": "coding"},
            timeout_s=1.0,
            token=restart_token_2,
        )
    finally:
        restart_s2.shutdown()
        restart_s2.server_close()
        restart_t2.join(timeout=2.0)


def test_persistent_client_evicts_connection_on_shutdown_and_connection_close():
    from deskpet.bridge import _PORT_CLIENTS

    close_next = {"value": False}
    seen_clients: list[tuple[str, int]] = []

    class EvictionHandler(JsonHTTPHandler):
        def do_GET(self) -> None:
            if not self._verify_loopback_request():
                return
            seen_clients.append(self.client_address)
            if close_next["value"]:
                self.close_connection = True
            self._send_json(200, {"ok": True, "service": "deskpet"})

        def do_POST(self) -> None:
            data = self._read_json_object()
            if data is None:
                return
            seen_clients.append(self.client_address)
            if self.path == "/shutdown":
                self.close_connection = True
            self._send_json(200, {"ok": True})

    server = LoopbackHTTPServer(("127.0.0.1", 0), EvictionHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Normal keep-alive caches connection
        assert probe_bridge(port, timeout_s=1.0) == {"ok": True, "service": "deskpet"}
        assert _PORT_CLIENTS[port].conn is not None

        # Server returning Connection: close evicts cached connection
        close_next["value"] = True
        assert probe_bridge(port, timeout_s=1.0) == {"ok": True, "service": "deskpet"}
        assert _PORT_CLIENTS[port].conn is None

        # Next request opens a fresh connection and caches it
        close_next["value"] = False
        assert probe_bridge(port, timeout_s=1.0) == {"ok": True, "service": "deskpet"}
        assert _PORT_CLIENTS[port].conn is not None
        assert seen_clients[2] != seen_clients[0]

        # /shutdown request evicts cached connection
        assert post_bridge(port, "/shutdown", {}, timeout_s=1.0, token="")
        assert _PORT_CLIENTS[port].conn is None

        # Subsequent request opens a new connection
        assert probe_bridge(port, timeout_s=1.0) == {"ok": True, "service": "deskpet"}
        assert seen_clients[4] != seen_clients[2]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_rejections_send_connection_close_and_drain_bounded_body(tmp_path: Path):
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        assert server.token is not None

        # 403 Forbidden origin over HTTP/1.1 keep-alive with body
        body_403 = b"x" * 4096
        req_403 = (
            f"POST /event HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{server.port}\r\n"
            f"Origin: https://evil.example\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body_403)}\r\n"
            f"Connection: keep-alive\r\n\r\n"
        ).encode("ascii") + body_403
        status, headers, _ = _raw_http_request(server.port, req_403)
        assert status == 403
        assert headers.get("connection") == "close"

        # 413 Payload too large (> MAX_REQUEST_BYTES, <= MAX_DRAIN_BYTES) over HTTP/1.1 keep-alive
        body_413 = b"y" * 24000
        req_413 = (
            f"POST /event HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{server.port}\r\n"
            f"Authorization: Bearer {server.token}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body_413)}\r\n"
            f"Connection: keep-alive\r\n\r\n"
        ).encode("ascii") + body_413
        status, headers, _ = _raw_http_request(server.port, req_413)
        assert status == 413
        assert headers.get("connection") == "close"

        # 415 Unsupported Media Type over HTTP/1.1 keep-alive with body
        body_415 = b"z" * 4096
        req_415 = (
            f"POST /event HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{server.port}\r\n"
            f"Authorization: Bearer {server.token}\r\n"
            f"Content-Type: text/plain\r\n"
            f"Content-Length: {len(body_415)}\r\n"
            f"Connection: keep-alive\r\n\r\n"
        ).encode("ascii") + body_415
        status, headers, _ = _raw_http_request(server.port, req_415)
        assert status == 415
        assert headers.get("connection") == "close"
    finally:
        server.stop()


def test_unknown_post_route_drains_body_and_closes_connection(tmp_path: Path):
    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        body = b'{"state":"coding"}'
        req_404 = (
            f"POST /unknown HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{server.port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: keep-alive\r\n\r\n"
        ).encode("ascii") + body
        status, headers, response_body = _raw_http_request(server.port, req_404)
        assert status == 404
        assert headers.get("connection") == "close"
        assert json.loads(response_body.decode("utf-8")) == {"error": "Not found"}
    finally:
        server.stop()


def test_is_deskpet_bridge_health_distinguishes_deskpet_from_other_services():
    from deskpet.bridge import is_deskpet_bridge_health

    assert (
        is_deskpet_bridge_health(
            {"ok": True, "petId": "amber", "state": "idle", "agentBusy": False}
        )
        is True
    )
    assert is_deskpet_bridge_health(None) is False
    assert is_deskpet_bridge_health({}) is False
    assert is_deskpet_bridge_health({"ok": True}) is False
    assert is_deskpet_bridge_health({"status": "UP"}) is False
    assert is_deskpet_bridge_health({"ok": False, "petId": "amber", "state": "idle"}) is False
    assert is_deskpet_bridge_health({"ok": True, "petId": "", "state": "idle"}) is False
    assert is_deskpet_bridge_health({"ok": True, "petId": "amber", "state": ""}) is False


def test_probe_bridge_preserves_read_timeout_after_fast_connect(tmp_path: Path):
    import time

    from deskpet.bridge import LOOPBACK_CONNECT_TIMEOUT_S

    def _slow_status() -> dict:
        time.sleep(LOOPBACK_CONNECT_TIMEOUT_S + 0.05)
        return {"ok": True, "service": "deskpet", "petId": "amber", "state": "idle"}

    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=_slow_status,
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        health = probe_bridge(server.port, timeout_s=0.5)
        assert health is not None
        assert health["petId"] == "amber"
    finally:
        server.stop()


def test_bridge_read_json_object_and_probe_bridge_handle_deeply_nested_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import socket
    import threading

    from deskpet import bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "MAX_REQUEST_BYTES", 32768)
    monkeypatch.setattr(bridge_mod, "MAX_HEALTH_RESPONSE_BYTES", 32768)

    nested = ("[" * 10000 + "]" * 10000).encode("utf-8")
    assert len(nested) == 20000

    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True, "service": "deskpet", "petId": "amber", "state": "idle"},
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        req = (
            f"POST /event HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{server.port}\r\n"
            f"Authorization: Bearer {server.token}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(nested)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + nested
        status, _, body = _raw_http_request(server.port, req)
        assert status == 400
        assert json.loads(body.decode("utf-8")) == {"error": "Invalid JSON"}
    finally:
        server.stop()

    # probe_bridge should return None when /health responds with deeply nested JSON.
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(2.0)
    fake_port = srv.getsockname()[1]

    def _serve_nested_health() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(1.0)
                conn.recv(4096)
                resp = (
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(nested)}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii") + nested
                conn.sendall(resp)
        except OSError:
            pass

    thread = threading.Thread(target=_serve_nested_health, daemon=True)
    thread.start()
    try:
        assert probe_bridge(fake_port, timeout_s=1.0) is None
        thread.join(timeout=2.0)
    finally:
        srv.close()


def _in_memory_http_request(http_server, raw: bytes) -> tuple[int, dict[str, str], bytes]:
    """Dispatch raw HTTP bytes directly to the server's handler without loopback WFP proxies."""
    import io

    class _MemorySocket:
        def __init__(self, data: bytes) -> None:
            self._rb = io.BytesIO(data)
            self._wb = io.BytesIO()

        def makefile(self, mode: str, _buffering: int = -1):
            return self._rb if "r" in mode else self._wb

        def setsockopt(self, *args, **kwargs) -> None:
            return None

        def settimeout(self, _timeout: float | None) -> None:
            return None

        def sendall(self, data: bytes) -> None:
            self._wb.write(data)

    sock = _MemorySocket(raw)
    http_server.RequestHandlerClass(sock, ("127.0.0.1", 0), http_server)
    response = sock._wb.getvalue()
    header_blob, _, body = response.partition(b"\r\n\r\n")
    lines = header_blob.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


def test_bridge_rejects_duplicate_security_and_framing_headers(tmp_path: Path):
    events: list[tuple[PetState, str, bool]] = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: events.append((st, msg, busy)),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        assert server.token is not None
        assert server._server is not None
        body = b'{"state":"coding","message":"hi"}'
        host = f"127.0.0.1:{server.port}"

        def _dispatch(raw: bytes) -> tuple[int, dict[str, str], bytes]:
            # Some local Windows HTTP filters strip duplicate Host lines on loopback TCP;
            # exercise the real handler directly for duplicate Host while keeping TCP for the rest.
            if raw.count(b"\r\nHost:") > 1:
                return _in_memory_http_request(server._server, raw)
            return _raw_http_request(server.port, raw)

        duplicate_get_cases = [
            f"Host: {host}\r\nHost: evil.example\r\n",
            f"Host: {host}\r\nOrigin: http://{host}\r\nOrigin: https://evil.example\r\n",
            f"Host: {host}\r\nSec-Fetch-Site: same-origin\r\nSec-Fetch-Site: cross-site\r\n",
            (
                f"Host: {host}\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Authorization: Bearer bad\r\n"
            ),
            f"Host: {host}\r\nContent-Type: application/json\r\nContent-Type: text/plain\r\n",
        ]
        for extra_headers in duplicate_get_cases:
            status, headers, resp_body = _dispatch(
                f"GET /health HTTP/1.1\r\n{extra_headers}Connection: keep-alive\r\n\r\n".encode(
                    "ascii"
                ),
            )
            assert status == 400
            assert headers.get("connection") == "close"
            payload = json.loads(resp_body.decode("utf-8"))
            assert "error" in payload
            assert "evil.example" not in payload["error"]
            assert server.token not in payload["error"]

        duplicate_post_cases = [
            (
                f"Host: {host}\r\n"
                f"Host: evil.example\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
            ),
            (
                f"Host: {host}\r\n"
                f"Origin: http://{host}\r\n"
                f"Origin: http://evil.example\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
            ),
            (
                f"Host: {host}\r\n"
                f"Sec-Fetch-Site: same-origin\r\n"
                f"Sec-Fetch-Site: cross-site\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
            ),
            (
                f"Host: {host}\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Authorization: Bearer other\r\n"
                f"Content-Type: application/json\r\n"
            ),
            (
                f"Host: {host}\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Type: text/plain\r\n"
            ),
        ]
        for extra_headers in duplicate_post_cases:
            status, headers, resp_body = _dispatch(
                (
                    f"POST /event HTTP/1.1\r\n"
                    f"{extra_headers}"
                    f"Content-Length: {len(body)}\r\n"
                    f"Connection: keep-alive\r\n\r\n"
                ).encode("ascii")
                + body,
            )
            assert status == 400
            assert headers.get("connection") == "close"
            assert "error" in json.loads(resp_body.decode("utf-8"))

        # Duplicate and comma-separated Content-Length headers -> 400 immediately without draining
        for cl_headers in (
            f"Content-Length: {len(body)}\r\nContent-Length: 999\r\n",
            f"Content-Length: {len(body)}\r\nContent-Length: {len(body)}\r\n",
            f"Content-Length: {len(body)}, {len(body)}\r\n",
            f"Content-Length: {len(body)}, 999\r\n",
        ):
            t0 = time.monotonic()
            status, headers, resp_body = _raw_http_request(
                server.port,
                (
                    f"POST /event HTTP/1.1\r\n"
                    f"Host: {host}\r\n"
                    f"Authorization: Bearer {server.token}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"{cl_headers}"
                    f"Connection: keep-alive\r\n\r\n"
                ).encode("ascii")
                + body,
            )
            assert time.monotonic() - t0 < 1.5
            assert status == 400
            assert headers.get("connection") == "close"
            assert "error" in json.loads(resp_body.decode("utf-8"))

        # _drain_bounded_body skips draining when Content-Length is duplicated or invalid
        for bad_cl in (
            "Content-Length: 4096\r\nContent-Length: 4096\r\n",
            "Content-Length: +4096\r\n",
            "Content-Length: 4_096\r\n",
        ):
            t0 = time.monotonic()
            status, headers, _ = _raw_http_request(
                server.port,
                (
                    f"POST /event HTTP/1.1\r\n"
                    f"Host: {host}\r\n"
                    f"Host: evil.example\r\n"
                    f"{bad_cl}"
                    f"Connection: keep-alive\r\n\r\n"
                ).encode("ascii"),
            )
            assert time.monotonic() - t0 < 1.5
            assert status == 400
            assert headers.get("connection") == "close"

        assert events == []
    finally:
        server.stop()


def test_bridge_rejects_non_rfc_content_length_and_short_reads(tmp_path: Path):
    events: list[tuple[PetState, str, bool]] = []
    characters: list[str] = []
    quit_calls: list[bool] = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: events.append((st, msg, busy)),
        on_character=lambda pid: characters.append(pid) or True,
        get_status=lambda: {"ok": True},
        on_quit=lambda: quit_calls.append(True),
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        assert server.token is not None
        host = f"127.0.0.1:{server.port}"
        body = b'{"state":"coding","message":"hello!"}'
        assert len(body) == 37

        for bad_length in ("+37", "-1", "3_7", "abc", "", "9" * 5000):
            t0 = time.monotonic()
            status, headers, resp_body = _raw_http_request(
                server.port,
                (
                    f"POST /event HTTP/1.1\r\n"
                    f"Host: {host}\r\n"
                    f"Authorization: Bearer {server.token}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {bad_length}\r\n"
                    f"Connection: keep-alive\r\n\r\n"
                ).encode("ascii")
                + body,
            )
            assert time.monotonic() - t0 < 1.5
            assert status == 400
            assert headers.get("connection") == "close"
            assert "error" in json.loads(resp_body.decode("utf-8"))

        # Truncated POST bodies (shorter than declared Content-Length) -> 400, no callbacks
        for endpoint, partial_body in (
            ("/event", b'{"state":"coding"}'),
            ("/character", b'{"petId":"amber"}'),
            ("/shutdown", b"{}"),
        ):
            with socket.create_connection(("127.0.0.1", server.port), timeout=2.0) as sock:
                sock.settimeout(2.0)
                sock.sendall(
                    (
                        f"POST {endpoint} HTTP/1.1\r\n"
                        f"Host: {host}\r\n"
                        f"Authorization: Bearer {server.token}\r\n"
                        f"Content-Type: application/json\r\n"
                        f"Content-Length: 100\r\n"
                        f"Connection: keep-alive\r\n\r\n"
                    ).encode("ascii")
                    + partial_body
                )
                sock.shutdown(socket.SHUT_WR)
                chunks: list[bytes] = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
            response = b"".join(chunks)
            header_blob, _, resp_body = response.partition(b"\r\n\r\n")
            lines = header_blob.decode("iso-8859-1").split("\r\n")
            status = int(lines[0].split(" ", 2)[1])
            headers = {
                k.strip().lower(): v.strip()
                for line in lines[1:]
                if ":" in line
                for k, v in [line.split(":", 1)]
            }
            assert status == 400
            assert headers.get("connection") == "close"
            assert "error" in json.loads(resp_body.decode("utf-8"))

        assert events == []
        assert characters == []
        assert quit_calls == []
    finally:
        server.stop()


def test_bridge_rejects_get_with_body_framing_and_allows_content_length_zero(tmp_path: Path):
    events: list[tuple[PetState, str, bool]] = []
    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: events.append((st, msg, busy)),
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0, token_file=tmp_path / "bridge.token")
    assert server.start() is True
    try:
        assert server.token is not None
        host = f"127.0.0.1:{server.port}"
        smuggled_body = b'{"state":"coding"}'
        smuggled_post = (
            f"POST /event HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Authorization: Bearer {server.token}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(smuggled_body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + smuggled_body

        # 1) Keep-alive GET with non-zero Content-Length + smuggled POST -> 400 + close, no callback
        status, headers, resp_body = _raw_http_request(
            server.port,
            (
                f"GET /health HTTP/1.1\r\n"
                f"Host: {host}\r\n"
                f"Content-Length: {len(smuggled_post)}\r\n"
                f"Connection: keep-alive\r\n\r\n"
            ).encode("ascii")
            + smuggled_post,
        )
        assert status == 400
        assert headers.get("connection") == "close"
        assert "error" in json.loads(resp_body.decode("utf-8"))

        # 2) Keep-alive GET with Transfer-Encoding: chunked + smuggled POST -> 501 + close
        status, headers, resp_body = _raw_http_request(
            server.port,
            (
                f"GET /health HTTP/1.1\r\n"
                f"Host: {host}\r\n"
                f"Transfer-Encoding: chunked\r\n"
                f"Connection: keep-alive\r\n\r\n"
                f"0\r\n\r\n"
            ).encode("ascii")
            + smuggled_post,
        )
        assert status == 501
        assert headers.get("connection") == "close"
        assert "error" in json.loads(resp_body.decode("utf-8"))

        # 3) Keep-alive GET with both Transfer-Encoding and Content-Length -> 400 + close
        status, headers, resp_body = _raw_http_request(
            server.port,
            (
                f"GET /health HTTP/1.1\r\n"
                f"Host: {host}\r\n"
                f"Transfer-Encoding: chunked\r\n"
                f"Content-Length: 0\r\n"
                f"Connection: keep-alive\r\n\r\n"
            ).encode("ascii"),
        )
        assert status == 400
        assert headers.get("connection") == "close"
        assert "error" in json.loads(resp_body.decode("utf-8"))

        # 4) Keep-alive GET with duplicate or invalid Content-Length -> 400 + close
        for bad_cl in (
            "Content-Length: 0\r\nContent-Length: 0\r\n",
            "Content-Length: +0\r\n",
            "Content-Length: 0, 0\r\n",
        ):
            status, headers, _ = _raw_http_request(
                server.port,
                (
                    f"GET /health HTTP/1.1\r\n"
                    f"Host: {host}\r\n"
                    f"{bad_cl}"
                    f"Connection: keep-alive\r\n\r\n"
                ).encode("ascii"),
            )
            assert status == 400
            assert headers.get("connection") == "close"

        assert events == []

        # 5) Compliant GET with single Content-Length: 0 (with OWS) keeps connection alive
        with socket.create_connection(("127.0.0.1", server.port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            req1 = (
                f"GET /health HTTP/1.1\r\n"
                f"Host: {host}\r\n"
                f"Content-Length:  0\t\r\n"
                f"Connection: keep-alive\r\n\r\n"
            ).encode("ascii")
            req2 = f"GET /health HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode(
                "ascii"
            )
            sock.sendall(req1 + req2)
            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
        combined = b"".join(chunks)
        assert combined.count(b"HTTP/1.1 200 OK") == 2
        assert b"Connection: keep-alive\r\n" in combined
    finally:
        server.stop()
