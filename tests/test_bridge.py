import json
import urllib.error
import urllib.request

from deskpet.behavior import PetController
from deskpet.bridge import BridgeCallbacks, BridgeServer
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
