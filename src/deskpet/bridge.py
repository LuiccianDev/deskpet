"""Loopback-only HTTP helpers, CSRF checks, and event bridge for Antigravity."""

from __future__ import annotations

import http.client
import json
import sys
import threading
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from deskpet.hooks import DEFAULT_BRIDGE_PORT, LOOPBACK_OPENER
from deskpet.models import PetState

MAX_REQUEST_BYTES = 16384
MAX_DRAIN_BYTES = 65536
MAX_HEALTH_RESPONSE_BYTES = 16384
DEFAULT_REQUEST_TIMEOUT_S = 5.0
MAX_CONCURRENT_REQUESTS = 32


class LoopbackHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound strictly to loopback without address reuse."""

    allow_reuse_address = False
    daemon_threads = True
    max_workers = MAX_CONCURRENT_REQUESTS

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        bind_and_activate: bool = True,
        *,
        max_workers: int | None = None,
    ) -> None:
        limit = self.max_workers if max_workers is None else max_workers
        if limit < 1:
            raise ValueError("max_workers must be >= 1")
        self._worker_slots = threading.BoundedSemaphore(limit)
        super().__init__(server_address, RequestHandlerClass, bind_and_activate)

    def process_request(self, request, client_address) -> None:
        if not self._worker_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._worker_slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()


class JsonHTTPHandler(BaseHTTPRequestHandler):
    """Shared JSON/static HTTP handler with loopback Host/Origin/CSRF protections."""

    timeout = DEFAULT_REQUEST_TIMEOUT_S

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _send_json(self, status: int, payload: dict) -> None:
        self._send_bytes(status, "application/json", json.dumps(payload).encode("utf-8"))

    def _drain_bounded_body(self) -> bool:
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len is not None else 0
        except ValueError:
            return True
        if 0 < length <= MAX_DRAIN_BYTES:
            try:
                self.rfile.read(length)
            except TimeoutError:
                self.close_connection = True
                return False
        return True

    def _reject_json(self, status: int, payload: dict) -> None:
        self.close_connection = True
        if not self._drain_bounded_body():
            return
        self._send_json(status, payload)

    def _is_loopback_origin(self, origin: str) -> bool:
        parsed = urlsplit(origin)
        return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost")

    def _verify_loopback_request(self, *, require_json_ct: bool = False) -> bool:
        raw_host = (self.headers.get("Host") or "").strip()
        if raw_host:
            hostname = (urlsplit(f"//{raw_host}").hostname or "").lower()
            if hostname not in ("127.0.0.1", "localhost", "::1"):
                self._reject_json(403, {"error": "Forbidden host"})
                return False

        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site == "cross-site":
            self._reject_json(403, {"error": "Cross-site request rejected"})
            return False

        origin = (self.headers.get("Origin") or "").strip()
        if origin and not self._is_loopback_origin(origin):
            self._reject_json(403, {"error": "Forbidden origin"})
            return False

        if require_json_ct:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._reject_json(415, {"error": "Content-Type must be application/json"})
                return False

        return True

    def _read_json_object(self) -> dict | None:
        """Read and validate a JSON object body; always sends error response on failure."""
        if not self._verify_loopback_request(require_json_ct=True):
            return None

        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len is not None else 0
        except ValueError:
            self._reject_json(400, {"error": "Invalid Content-Length"})
            return None

        if length < 0 or length > MAX_REQUEST_BYTES:
            self._reject_json(413, {"error": "Payload too large"})
            return None

        if length > 0:
            try:
                raw = self.rfile.read(length)
            except TimeoutError:
                self.close_connection = True
                return None
        else:
            raw = b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "Invalid JSON"})
            return None

        if not isinstance(data, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return None
        return data


def probe_bridge(port: int, *, timeout_s: float = 0.25) -> dict | None:
    """Query the running desktop pet health endpoint, returning None if unreachable."""
    if not (1 <= port <= 65535):
        return None
    try:
        with LOOPBACK_OPENER.open(f"http://127.0.0.1:{port}/health", timeout=timeout_s) as resp:
            if resp.status == 200:
                raw = resp.read(MAX_HEALTH_RESPONSE_BYTES + 1)
                if len(raw) > MAX_HEALTH_RESPONSE_BYTES:
                    return None
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else None
    except (
        OSError,
        http.client.HTTPException,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
    ):
        return None
    return None


def post_bridge(port: int, path: str, payload: dict, *, timeout_s: float = 0.3) -> bool:
    """Best-effort JSON POST to the loopback desktop bridge."""
    if not (1 <= port <= 65535):
        return False
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with LOOPBACK_OPENER.open(req, timeout=timeout_s) as resp:
            return resp.status == 200
    except (OSError, http.client.HTTPException, ValueError, OverflowError):
        return False


@dataclass(frozen=True)
class BridgeCallbacks:
    """Thread-safe callbacks invoked when loopback HTTP requests arrive."""

    on_event: Callable[[PetState, str, bool], None]
    on_character: Callable[[str], bool]
    get_status: Callable[[], dict]
    on_quit: Callable[[], None] | None = None
    on_trigger_event: Callable[[PetState, str, bool, str], None] | None = None


def _make_handler(callbacks: BridgeCallbacks) -> type[JsonHTTPHandler]:
    class BridgeHandler(JsonHTTPHandler):
        def do_GET(self) -> None:
            if not self._verify_loopback_request():
                return
            path = urlsplit(self.path).path
            if path != "/health":
                self._send_json(404, {"error": "Not found"})
                return
            self._send_json(200, callbacks.get_status())

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            if path == "/event":
                data = self._read_json_object()
                if data is None:
                    return
                try:
                    state = PetState(data.get("state", ""))
                except ValueError:
                    self._send_json(400, {"error": "Invalid pet state"})
                    return
                raw_msg = data.get("message")
                message = raw_msg if isinstance(raw_msg, str) else ""
                busy = bool(data.get("agentBusy", False))
                raw_trigger = data.get("trigger")
                trigger = raw_trigger.strip() if isinstance(raw_trigger, str) else ""
                if callbacks.on_trigger_event is not None:
                    callbacks.on_trigger_event(state, message, busy, trigger)
                else:
                    callbacks.on_event(state, message, busy)
                self._send_json(200, {"ok": True, "state": state.value})
                return

            if path == "/character":
                data = self._read_json_object()
                if data is None:
                    return
                pet_id = data.get("petId")
                if not isinstance(pet_id, str) or not pet_id.strip():
                    self._send_json(400, {"error": "Missing petId"})
                    return
                if not callbacks.on_character(pet_id.strip()):
                    self._send_json(404, {"error": f"Unknown petId: {pet_id}"})
                    return
                self._send_json(200, {"ok": True, "petId": pet_id.strip()})
                return

            if path == "/shutdown":
                data = self._read_json_object()
                if data is None:
                    return
                if callbacks.on_quit is not None:
                    callbacks.on_quit()
                self._send_json(200, {"ok": True})
                return

            self._send_json(404, {"error": "Not found"})

    return BridgeHandler


class BridgeServer:
    """Manages a background LoopbackHTTPServer bound strictly to 127.0.0.1."""

    def __init__(self, callbacks: BridgeCallbacks, port: int = DEFAULT_BRIDGE_PORT) -> None:
        self._callbacks = callbacks
        self._requested_port = port
        self._server: LoopbackHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self._requested_port

    def start(self) -> bool:
        if self._server is not None:
            return True
        if not (0 <= self._requested_port <= 65535):
            print(
                f"Warning: deskpet HTTP bridge disabled for invalid port {self._requested_port}",
                file=sys.stderr,
            )
            return False
        handler = _make_handler(self._callbacks)
        try:
            server = LoopbackHTTPServer(("127.0.0.1", self._requested_port), handler)
        except (OSError, OverflowError) as exc:
            print(
                f"Warning: deskpet HTTP bridge disabled on "
                f"127.0.0.1:{self._requested_port} ({exc})",
                file=sys.stderr,
            )
            return False
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._server = server
        self._thread = thread
        return True

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=2.0)
