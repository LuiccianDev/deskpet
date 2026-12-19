"""Loopback-only HTTP helpers, CSRF checks, and event bridge for Antigravity."""

from __future__ import annotations

import contextlib
import hmac
import http.client
import json
import os
import re
import secrets
import socket
import sys
import threading
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from deskpet.fs_safety import (
    atomic_write_text,
    read_regular_file_text,
    reject_symlink_ancestors,
)
from deskpet.hooks import (
    DEFAULT_BRIDGE_PORT,
    MAX_BRIDGE_TOKEN_BYTES,
    MAX_MESSAGE_LEN,
    MAX_TRIGGER_LEN,
    default_bridge_token_file,
    read_bridge_token,
    sanitize_text,
)
from deskpet.models import PetState

LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

MAX_REQUEST_BYTES = 16384
MAX_DRAIN_BYTES = 65536
MAX_HEALTH_RESPONSE_BYTES = 16384
BRIDGE_SERVICE_NAME = "deskpet"
DEFAULT_REQUEST_TIMEOUT_S = 5.0
MAX_CONCURRENT_REQUESTS = 32
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_DEFAULT_FRAME_ANCESTORS = (
    "'self'",
    "http://127.0.0.1:*",
    "http://localhost:*",
    "http://[::1]:*",
    "https://127.0.0.1:*",
    "https://localhost:*",
    "https://[::1]:*",
    "vscode-webview:",
    "vscode-file:",
    "antigravity:",
)
_FRAME_ANCESTOR_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:$")
_FRAME_ANCESTOR_ORIGIN_RE = re.compile(
    r"^[a-zA-Z][a-zA-Z0-9+.-]*://(?:\[[0-9a-fA-F:]+\]|[a-zA-Z0-9.-]+)(?::(?P<port>\d{1,5}|\*))?$"
)
_HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)
_API_CSP = "default-src 'none'; frame-ancestors 'none'"
_SINGLE_VALUE_HEADERS = (
    "Host",
    "Origin",
    "Sec-Fetch-Site",
    "Authorization",
    "Content-Type",
)
_CONTENT_LENGTH_RE = re.compile(r"^[0-9]+$")


def _is_valid_frame_ancestor_token(entry: str) -> bool:
    """Return True if entry is a safe CSP frame-ancestors scheme or origin source."""
    if not entry or entry == "*" or ";" in entry or "," in entry:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in entry):
        return False
    if _FRAME_ANCESTOR_SCHEME_RE.match(entry):
        return entry.lower() not in ("http:", "https:")
    match = _FRAME_ANCESTOR_ORIGIN_RE.match(entry)
    if not match:
        return False
    port = match.group("port")
    if port is not None and port != "*":
        port_num = int(port)
        if not 1 <= port_num <= 65535:
            return False
    return True


def _write_bridge_token(path: Path, token: str) -> None:
    """Atomically write the bridge bearer token with user-only permissions."""
    atomic_write_text(
        path,
        token,
        dir_mode=0o700,
        file_mode=0o600,
        prefix=".bridge-token-",
        suffix=".tmp",
    )


def _remove_bridge_token(path: Path, expected_token: str) -> None:
    """Remove the bridge token file if it is a regular non-symlink file matching this session."""
    try:
        reject_symlink_ancestors(path.parent)
        raw_text, _st = read_regular_file_text(path, max_bytes=MAX_BRIDGE_TOKEN_BYTES)
        current = raw_text.strip()
        if hmac.compare_digest(current, expected_token):
            path.unlink(missing_ok=True)
    except (OSError, UnicodeDecodeError):
        return


class LoopbackHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound strictly to loopback without address reuse."""

    allow_reuse_address = False
    daemon_threads = True
    block_on_close = False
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
        self._active_requests_lock = threading.Lock()
        self._active_requests: set[socket.socket] = set()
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
        with self._active_requests_lock:
            self._active_requests.add(request)
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._active_requests_lock:
                self._active_requests.discard(request)
            self._worker_slots.release()

    def server_close(self) -> None:
        super().server_close()
        with self._active_requests_lock:
            active = list(self._active_requests)
        for req in active:
            with contextlib.suppress(OSError):
                req.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                req.close()


class JsonHTTPHandler(BaseHTTPRequestHandler):
    """Shared JSON/static HTTP handler with loopback Host/Origin/CSRF protections."""

    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = DEFAULT_REQUEST_TIMEOUT_S
    # When True, Host/Origin must target the exact bound port and only same-origin/none
    # fetch metadata is accepted. Embedded UIs served through an IDE proxy set this to False.
    strict_loopback_port = True

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _log_rejection(self, reason: str) -> None:
        print(
            f"deskpet http: rejected {self.command} {urlsplit(self.path).path}: {reason} "
            f"(Host={self.headers.get('Host')!r}, Origin={self.headers.get('Origin')!r}, "
            f"Sec-Fetch-Site={self.headers.get('Sec-Fetch-Site')!r})",
            file=sys.stderr,
        )

    def _html_csp(self) -> str:
        ancestors = list(_DEFAULT_FRAME_ANCESTORS)
        raw_extra = os.environ.get("DESKPET_FRAME_ANCESTORS", "")
        if raw_extra:
            for token in raw_extra.split(" "):
                if not token:
                    continue
                if not _is_valid_frame_ancestor_token(token):
                    print(
                        f"deskpet http: ignoring invalid DESKPET_FRAME_ANCESTORS token: {token!r}",
                        file=sys.stderr,
                    )
                    continue
                if token not in ancestors:
                    ancestors.append(token)
        return f"{_HTML_CSP}; frame-ancestors {' '.join(ancestors)}"

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        data: bytes,
        *,
        cache_control: str = "no-store",
        etag: str | None = None,
    ) -> None:
        media_type = content_type.split(";", 1)[0].strip().lower()
        is_html = media_type == "text/html"
        self.send_response(status)
        if status != 304 and content_type:
            self.send_header("Content-Type", content_type)
        if status != 304:
            self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        if etag is not None:
            self.send_header("ETag", etag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if not is_html:
            self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", self._html_csp() if is_html else _API_CSP)
        self.send_header("Connection", "close" if self.close_connection else "keep-alive")
        self.end_headers()
        if status != 304:
            self.wfile.write(data)
        self.wfile.flush()

    def _send_json(self, status: int, payload: dict) -> None:
        self._send_bytes(status, "application/json", json.dumps(payload).encode("utf-8"))

    def _has_transfer_encoding(self) -> bool:
        return bool(self.headers.get_all("Transfer-Encoding"))

    def _parse_content_length(self) -> tuple[bool, int | None]:
        """Parse Content-Length strictly per RFC 9112 Section 6.3 (single 1*DIGIT value)."""
        values = self.headers.get_all("Content-Length") or ()
        if not values:
            return True, None
        if len(values) > 1:
            return False, None
        trimmed = values[0].strip(" \t")
        if not _CONTENT_LENGTH_RE.fullmatch(trimmed):
            return False, None
        try:
            return True, int(trimmed)
        except ValueError:
            return False, None

    def _validate_single_value_headers(self) -> bool:
        """Reject duplicate security or framing-sensitive headers per RFC 9112 Section 3.2."""
        for header_name in _SINGLE_VALUE_HEADERS:
            if len(self.headers.get_all(header_name) or ()) > 1:
                self._log_rejection(f"duplicate {header_name.lower()} header")
                self._reject_json(400, {"error": f"Duplicate {header_name} header"})
                return False
        return True

    def _validate_framing(self, *, allow_body: bool) -> int | None:
        """Validate Transfer-Encoding and Content-Length headers without draining on error."""
        if self._has_transfer_encoding():
            self.close_connection = True
            if self.headers.get_all("Content-Length"):
                self._send_json(
                    400,
                    {"error": "Conflicting Transfer-Encoding and Content-Length headers"},
                )
            else:
                self._send_json(501, {"error": "Transfer-Encoding is not supported"})
            return None

        valid_cl, length = self._parse_content_length()
        if not valid_cl:
            self.close_connection = True
            self._send_json(400, {"error": "Invalid Content-Length"})
            return None

        resolved_len = 0 if length is None else length
        if not allow_body and resolved_len > 0:
            self.close_connection = True
            self._send_json(400, {"error": "Request body is not allowed for this method"})
            return None
        return resolved_len

    def _drain_bounded_body(self) -> bool:
        if self._has_transfer_encoding():
            return True
        valid_cl, length = self._parse_content_length()
        if not valid_cl or length is None:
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

    def _parse_loopback_host_port(self, raw_host: str) -> int | None:
        try:
            parsed = urlsplit(f"//{raw_host}")
        except ValueError:
            return None
        if (
            parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        hostname = (parsed.hostname or "").lower()
        if hostname not in _LOOPBACK_HOSTS:
            return None
        try:
            return parsed.port if parsed.port is not None else 80
        except ValueError:
            return None

    def _is_loopback_origin(self, origin: str, *, expected_port: int) -> bool:
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return False
        allowed_schemes = ("http",) if self.strict_loopback_port else ("http", "https")
        if (
            parsed.scheme not in allowed_schemes
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            return False
        hostname = (parsed.hostname or "").lower()
        if hostname not in _LOOPBACK_HOSTS:
            return False
        default_port = 443 if parsed.scheme == "https" else 80
        try:
            port = parsed.port if parsed.port is not None else default_port
        except ValueError:
            return False
        return port == expected_port

    def _verify_loopback_request(
        self,
        *,
        require_json_ct: bool = False,
        allow_cross_site: bool = False,
    ) -> bool:
        if not self._validate_single_value_headers():
            return False

        raw_host = (self.headers.get("Host") or "").strip()
        host_port = self._parse_loopback_host_port(raw_host) if raw_host else None
        if host_port is None or (
            self.strict_loopback_port and host_port != self.server.server_port
        ):
            self._log_rejection("forbidden host")
            self._reject_json(403, {"error": "Forbidden host"})
            return False

        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if not allow_cross_site and fetch_site and fetch_site not in ("same-origin", "none"):
            self._log_rejection("cross-site fetch metadata")
            self._reject_json(403, {"error": "Cross-site request rejected"})
            return False

        origin = (self.headers.get("Origin") or "").strip()
        expected_origin_port = self.server.server_port if self.strict_loopback_port else host_port
        if (
            not allow_cross_site
            and origin
            and not self._is_loopback_origin(origin, expected_port=expected_origin_port)
        ):
            self._log_rejection("forbidden origin")
            self._reject_json(403, {"error": "Forbidden origin"})
            return False

        if require_json_ct:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._reject_json(415, {"error": "Content-Type must be application/json"})
                return False

        return True

    def _verify_bearer_token(self, expected_token: str) -> bool:
        auth = (self.headers.get("Authorization") or "").strip()
        scheme, sep, raw_token = auth.partition(" ")
        provided = raw_token.strip()
        if (
            not sep
            or scheme.lower() != "bearer"
            or not provided
            or not hmac.compare_digest(provided, expected_token)
        ):
            self._reject_json(401, {"error": "Unauthorized"})
            return False
        return True

    def _read_json_object(self, *, bearer_token: str | None = None) -> dict | None:
        """Read and validate a JSON object body; always sends error response on failure."""
        length = self._validate_framing(allow_body=True)
        if length is None:
            return None
        if not self._verify_loopback_request(require_json_ct=False):
            return None
        if bearer_token is not None and not self._verify_bearer_token(bearer_token):
            return None
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._reject_json(415, {"error": "Content-Type must be application/json"})
            return None

        if length > MAX_REQUEST_BYTES:
            self._reject_json(413, {"error": "Payload too large"})
            return None

        if length > 0:
            try:
                raw = self.rfile.read(length)
            except OSError:
                self.close_connection = True
                return None
            if len(raw) != length:
                self.close_connection = True
                with contextlib.suppress(OSError):
                    self._send_json(400, {"error": "Incomplete request body"})
                return None
        else:
            raw = b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            self._send_json(400, {"error": "Invalid JSON"})
            return None

        if not isinstance(data, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return None
        return data


LOOPBACK_CONNECT_TIMEOUT_S = 0.06


class _LoopbackHTTPConnection(http.client.HTTPConnection):
    """Loopback HTTP/1.1 connection with TCP_NODELAY and fast connect timeout."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        timeout: float | None = None,
        *,
        connect_timeout: float | None = None,
    ) -> None:
        super().__init__(host, port=port, timeout=timeout)
        self._connect_timeout = connect_timeout

    def connect(self) -> None:
        read_timeout = self.timeout
        if self._connect_timeout is not None and (
            read_timeout is None or self._connect_timeout < read_timeout
        ):
            self.timeout = self._connect_timeout
        try:
            super().connect()
        finally:
            self.timeout = read_timeout
        if self.sock is not None:
            self.sock.settimeout(read_timeout)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


@dataclass
class _PortClientSlot:
    lock: threading.Lock
    conn: _LoopbackHTTPConnection | None = None


_PORT_CLIENTS_LOCK = threading.Lock()
_PORT_CLIENTS: dict[int, _PortClientSlot] = {}


def _get_port_client_slot(port: int) -> _PortClientSlot:
    with _PORT_CLIENTS_LOCK:
        slot = _PORT_CLIENTS.get(port)
        if slot is None:
            slot = _PortClientSlot(lock=threading.Lock())
            _PORT_CLIENTS[port] = slot
        return slot


def _close_slot_connection(slot: _PortClientSlot) -> None:
    conn = slot.conn
    slot.conn = None
    if conn is not None:
        with contextlib.suppress(OSError):
            conn.close()


def _response_requests_close(resp: http.client.HTTPResponse) -> bool:
    if resp.will_close:
        return True
    conn_hdr = resp.getheader("Connection") or ""
    return "close" in {token.strip().lower() for token in conn_hdr.split(",")}


def _request_loopback(
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout_s: float,
    max_response_bytes: int = MAX_HEALTH_RESPONSE_BYTES,
) -> tuple[int, bytes] | None:
    """Send a persistent HTTP/1.1 request to 127.0.0.1:<port>, reconnecting once if stale."""
    slot = _get_port_client_slot(port)
    close_after = urlsplit(path).path == "/shutdown"
    req_headers = dict(headers) if headers else {}
    req_headers["Connection"] = "close" if close_after else "keep-alive"

    with slot.lock:
        for attempt in range(2):
            reused = slot.conn is not None
            conn = slot.conn
            if conn is None:
                conn = _LoopbackHTTPConnection(
                    "127.0.0.1",
                    port,
                    timeout=timeout_s,
                    connect_timeout=min(timeout_s, LOOPBACK_CONNECT_TIMEOUT_S),
                )
                slot.conn = conn
            try:
                conn.timeout = timeout_s
                if conn.sock is not None:
                    conn.sock.settimeout(timeout_s)
                conn.request(method, path, body=body, headers=req_headers)
                resp = conn.getresponse()
                raw = resp.read(max_response_bytes + 1)
                oversized = len(raw) > max_response_bytes
                if oversized or close_after or _response_requests_close(resp) or conn.sock is None:
                    _close_slot_connection(slot)
                if oversized:
                    return None
                return resp.status, raw
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, OSError) as exc:
                _close_slot_connection(slot)
                if reused and attempt == 0 and not isinstance(exc, TimeoutError):
                    continue
                return None
            except (http.client.HTTPException, ValueError, OverflowError):
                _close_slot_connection(slot)
                return None
    return None


def probe_bridge(port: int, *, timeout_s: float = 0.25) -> dict | None:
    """Query the running desktop pet health endpoint, returning None if unreachable."""
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return None
    result = _request_loopback(
        port,
        "GET",
        "/health",
        timeout_s=timeout_s,
        max_response_bytes=MAX_HEALTH_RESPONSE_BYTES,
    )
    if result is None:
        return None
    status, raw = result
    if status != 200:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        if (
            isinstance(data, dict)
            and data.get("ok") is True
            and data.get("service") == BRIDGE_SERVICE_NAME
        ):
            return data
        return None
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None


def is_deskpet_bridge_health(payload: dict | None) -> bool:
    """Return True if payload matches a live deskpet BridgeServer /health response."""
    return (
        isinstance(payload, dict)
        and payload.get("ok") is True
        and isinstance(payload.get("petId"), str)
        and bool(payload["petId"])
        and isinstance(payload.get("state"), str)
        and bool(payload["state"])
    )


def post_bridge(
    port: int,
    path: str,
    payload: dict,
    *,
    timeout_s: float = 0.3,
    token: str | None = None,
    token_file: Path | None = None,
) -> bool:
    """Best-effort JSON POST to the loopback desktop bridge."""
    if not (1 <= port <= 65535):
        return False
    resolved_token = token if token is not None else read_bridge_token(token_file)
    headers = {"Content-Type": "application/json"}
    if resolved_token:
        headers["Authorization"] = f"Bearer {resolved_token}"
    try:
        body = json.dumps(payload).encode("utf-8")
    except (TypeError, ValueError):
        return False
    result = _request_loopback(
        port,
        "POST",
        path,
        body=body,
        headers=headers,
        timeout_s=timeout_s,
        max_response_bytes=MAX_HEALTH_RESPONSE_BYTES,
    )
    return result is not None and result[0] == 200


@dataclass(frozen=True)
class BridgeCallbacks:
    """Thread-safe callbacks invoked when loopback HTTP requests arrive."""

    on_event: Callable[[PetState, str, bool], None]
    on_character: Callable[[str], bool]
    get_status: Callable[[], dict]
    on_quit: Callable[[], None] | None = None
    on_trigger_event: Callable[[PetState, str, bool, str], None] | None = None


def _make_handler(callbacks: BridgeCallbacks, bearer_token: str) -> type[JsonHTTPHandler]:
    class BridgeHandler(JsonHTTPHandler):
        def do_GET(self) -> None:
            if self._validate_framing(allow_body=False) is None:
                return
            if not self._verify_loopback_request():
                return
            path = urlsplit(self.path).path
            if path != "/health":
                self._send_json(404, {"error": "Not found"})
                return
            status = dict(callbacks.get_status())
            status.setdefault("service", BRIDGE_SERVICE_NAME)
            self._send_json(200, status)

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            if path == "/event":
                data = self._read_json_object(bearer_token=bearer_token)
                if data is None:
                    return
                try:
                    state = PetState(data.get("state", ""))
                except ValueError:
                    self._send_json(400, {"error": "Invalid pet state"})
                    return
                message = sanitize_text(data.get("message"), max_len=MAX_MESSAGE_LEN)
                busy = bool(data.get("agentBusy", False))
                trigger = sanitize_text(data.get("trigger"), max_len=MAX_TRIGGER_LEN)
                if callbacks.on_trigger_event is not None:
                    callbacks.on_trigger_event(state, message, busy, trigger)
                else:
                    callbacks.on_event(state, message, busy)
                self._send_json(200, {"ok": True, "state": state.value})
                return

            if path == "/character":
                data = self._read_json_object(bearer_token=bearer_token)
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
                data = self._read_json_object(bearer_token=bearer_token)
                if data is None:
                    return
                if callbacks.on_quit is not None:
                    callbacks.on_quit()
                self.close_connection = True
                self._send_json(200, {"ok": True})
                return

            if self._validate_framing(allow_body=True) is None:
                return
            if not self._verify_loopback_request():
                return
            self._reject_json(404, {"error": "Not found"})

    return BridgeHandler


class BridgeServer:
    """Manages a background LoopbackHTTPServer bound strictly to 127.0.0.1."""

    def __init__(
        self,
        callbacks: BridgeCallbacks,
        port: int = DEFAULT_BRIDGE_PORT,
        *,
        token_file: Path | None = None,
    ) -> None:
        self._callbacks = callbacks
        self._requested_port = port
        self._token_file = token_file
        self._active_token_file: Path | None = None
        self._token: str | None = None
        self._server: LoopbackHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self._requested_port

    @property
    def token(self) -> str | None:
        return self._token

    @property
    def token_file(self) -> Path:
        if self._active_token_file is not None:
            return self._active_token_file
        return self._token_file or default_bridge_token_file()

    def start(self) -> bool:
        if self._server is not None:
            return True
        if not (0 <= self._requested_port <= 65535):
            print(
                f"Warning: deskpet HTTP bridge disabled for invalid port {self._requested_port}",
                file=sys.stderr,
            )
            return False
        token = secrets.token_urlsafe(32)
        handler = _make_handler(self._callbacks, token)
        try:
            server = LoopbackHTTPServer(("127.0.0.1", self._requested_port), handler)
        except (OSError, OverflowError) as exc:
            print(
                f"Warning: deskpet HTTP bridge disabled on "
                f"127.0.0.1:{self._requested_port} ({exc})",
                file=sys.stderr,
            )
            return False
        token_path = self._token_file or default_bridge_token_file()
        try:
            _write_bridge_token(token_path, token)
        except OSError as exc:
            server.server_close()
            print(
                f"Warning: deskpet HTTP bridge disabled (failed to write token file: {exc})",
                file=sys.stderr,
            )
            return False
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._server = server
        self._thread = thread
        self._token = token
        self._active_token_file = token_path
        return True

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        token = self._token
        token_path = self._active_token_file
        self._server = None
        self._thread = None
        self._token = None
        self._active_token_file = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=2.0)
        if token_path is not None and token is not None:
            _remove_bridge_token(token_path, token)
