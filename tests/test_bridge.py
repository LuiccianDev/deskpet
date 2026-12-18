import json
import os
import socket
import stat
import urllib.error
import urllib.request
from pathlib import Path

from deskpet.behavior import PetController
from deskpet.bridge import BridgeCallbacks, BridgeServer, post_bridge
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
            assert json.loads(hresp.read().decode("utf-8"))["petId"] == "ryu-chan"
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
            urllib.request.urlopen(bad_char, timeout=2)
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
            headers={
                "Content-Type": "text/plain",
                "Authorization": f"Bearer {server.token}",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(ct_req, timeout=2)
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
            urllib.request.urlopen(bad_ct, timeout=2)
            raise AssertionError("expected 415")
        except urllib.error.HTTPError as exc:
            assert exc.code == 415
    finally:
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


def test_bridge_token_write_replaces_symlink_without_modifying_target(tmp_path: Path):
    target = tmp_path / "victim.txt"
    target.write_text("original-secret", encoding="utf-8")
    token_link = tmp_path / "bridge.token"
    try:
        os.symlink(target, token_link)
    except OSError:
        return

    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True},
    )
    server = BridgeServer(cb, port=0, token_file=token_link)
    assert server.start() is True
    try:
        assert not token_link.is_symlink()
        assert target.read_text(encoding="utf-8") == "original-secret"
        assert token_link.read_text(encoding="utf-8").strip() == server.token
    finally:
        server.stop()
    assert target.read_text(encoding="utf-8") == "original-secret"
