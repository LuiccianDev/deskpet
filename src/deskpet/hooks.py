"""Antigravity lifecycle hook mapping and atomic state snapshot persistence."""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from deskpet.fs_safety import (
    DEFAULT_LOCK_TIMEOUT_S,
    advisory_file_lock,
    atomic_write_text,
    read_regular_file_text,
    reject_symlink_ancestors,
)
from deskpet.models import SAFE_ID_RE, PetState

DEFAULT_BRIDGE_PORT = 47890
DEFAULT_HOOK_TIMEOUT_S = 0.2
MAX_HOOK_LOCK_TIMEOUT_S = 0.05
DEFAULT_PET_ID = "ryu-chan"
MAX_STATE_FILE_BYTES = 64 * 1024
MAX_BRIDGE_TOKEN_BYTES = 4096
MAX_BRIDGE_RESPONSE_BYTES = 64 * 1024
STATE_LOCK_FILENAME = ".state.lock"
MAX_HOOK_STDIN_BYTES = 2 * 1024 * 1024
MAX_TOOL_NAME_LEN = 128
MAX_TRIGGER_LEN = 160
MAX_MESSAGE_LEN = 160
MAX_SOURCE_LEN = 64
MAX_UPDATED_AT_LEN = 64

_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


@dataclass(frozen=True)
class HookEvent:
    """Mapped pet transition produced from an Antigravity lifecycle hook."""

    state: PetState
    message: str
    agent_busy: bool
    source: str
    trigger: str = ""


@dataclass(frozen=True)
class StateSnapshot:
    """Serialized state snapshot shared between hooks, desktop pet, and sidecar."""

    state: PetState
    message: str
    agent_busy: bool
    pet_id: str
    source: str
    updated_at: str
    trigger: str = ""

    def to_dict(self) -> dict:
        return {
            "state": self.state.value,
            "message": self.message,
            "agentBusy": self.agent_busy,
            "petId": self.pet_id,
            "source": self.source,
            "updatedAt": self.updated_at,
            "trigger": self.trigger,
        }


_SIMPLE_EVENT_MAP: dict[str, tuple[PetState, str, bool]] = {
    "SessionStart": (PetState.WAVING, "Hi~!", False),
    "PreInvocation": (PetState.WAITING, "Thinking...", True),
    "PostInvocation": (PetState.IDLE, "", False),
}


def resolve_bridge_port(explicit_port: int | None = None) -> int:
    """Resolve bridge port from CLI arg or DESKPET_PORT, validating 1..65535."""
    if explicit_port is not None:
        return explicit_port if 1 <= explicit_port <= 65535 else DEFAULT_BRIDGE_PORT
    raw_env = os.environ.get("DESKPET_PORT", "").strip()
    if raw_env.isdigit():
        parsed = int(raw_env)
        if 1 <= parsed <= 65535:
            return parsed
    return DEFAULT_BRIDGE_PORT


def default_state_file() -> Path:
    """Return the shared state snapshot path, honoring DESKPET_DATA_DIR."""
    base = os.environ.get("DESKPET_DATA_DIR", "").strip()
    root = Path(base) if base else (Path.home() / ".deskpet")
    return root / "state.json"


def default_bridge_token_file(state_file: Path | None = None) -> Path:
    """Return the bridge session token path beside the shared state snapshot."""
    target = state_file or default_state_file()
    return target.parent / "bridge.token"


def read_bridge_token(token_file: Path | None = None) -> str | None:
    """Read the active bridge bearer token, failing open (None) on missing/unreadable files."""
    path = token_file or default_bridge_token_file()
    try:
        reject_symlink_ancestors(path.parent)
        raw_text, _st = read_regular_file_text(path, max_bytes=MAX_BRIDGE_TOKEN_BYTES)
    except (OSError, UnicodeDecodeError):
        return None
    token = raw_text.strip()
    if not token or not token.isascii() or "\r" in token or "\n" in token:
        return None
    return token


def _is_error_payload(payload: dict) -> bool:
    if payload.get("is_error") or payload.get("isError") or payload.get("error"):
        return True
    if str(payload.get("terminationReason") or "").upper() == "ERROR":
        return True
    for key in ("tool_response", "toolResponse"):
        response = payload.get(key)
        if isinstance(response, dict) and (response.get("isError") or response.get("error")):
            return True
    return False


def read_bounded_utf8_stdin(
    stream: object | None = None,
    *,
    max_bytes: int = MAX_HOOK_STDIN_BYTES,
) -> str:
    """Read UTF-8 text from stdin up to max_bytes, returning empty string on overflow."""
    source = sys.stdin if stream is None else stream
    if source is None or max_bytes <= 0:
        return ""
    buf = getattr(source, "buffer", None)
    if buf is not None:
        raw = buf.read(max_bytes + 1)
        if not raw or len(raw) > max_bytes:
            return ""
        return raw.decode("utf-8", errors="replace")
    text = source.read(max_bytes + 1)
    if not text or len(text.encode("utf-8", errors="replace")) > max_bytes:
        return ""
    return text


def sanitize_text(value: object, *, max_len: int) -> str:
    """Strip ANSI escape sequences and control characters, then truncate to max_len."""
    if not isinstance(value, str) or max_len <= 0:
        return ""
    cleaned = _ANSI_ESCAPE_RE.sub("", value)
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip()
    return cleaned


def _sanitize_pet_id(value: object) -> str:
    """Return value if it is a valid pet ID matching SAFE_ID_RE, else DEFAULT_PET_ID."""
    if isinstance(value, str) and SAFE_ID_RE.fullmatch(value) is not None:
        return value
    return DEFAULT_PET_ID


def _extract_tool_name(payload: dict) -> str:
    direct = payload.get("tool_name") or payload.get("toolName")
    cleaned = sanitize_text(direct, max_len=MAX_TOOL_NAME_LEN)
    if cleaned:
        return cleaned
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        return sanitize_text(tool_call.get("name"), max_len=MAX_TOOL_NAME_LEN)
    return ""


def map_hook_payload(payload: dict) -> HookEvent | None:
    """Translate an Antigravity hook JSON payload into a HookEvent, or None if unknown."""
    event_name = (
        payload.get("hookEventName") or payload.get("hook_event_name") or payload.get("event")
    )
    if not isinstance(event_name, str) or not event_name:
        return None

    source = f"hook:{event_name}"
    if event_name in _SIMPLE_EVENT_MAP:
        state, message, busy = _SIMPLE_EVENT_MAP[event_name]
        return HookEvent(
            state=state,
            message=sanitize_text(message, max_len=MAX_MESSAGE_LEN),
            agent_busy=busy,
            source=source,
            trigger=sanitize_text(event_name, max_len=MAX_TRIGGER_LEN),
        )

    if event_name == "PreToolUse":
        tool = _extract_tool_name(payload)
        msg = sanitize_text(
            "Running..." if "command" in tool.lower() else "Coding...",
            max_len=MAX_MESSAGE_LEN,
        )
        trigger = sanitize_text(
            f"PreToolUse:{tool}" if tool else "PreToolUse",
            max_len=MAX_TRIGGER_LEN,
        )
        return HookEvent(
            state=PetState.CODING,
            message=msg,
            agent_busy=True,
            source=source,
            trigger=trigger,
        )

    if event_name == "PostToolUse":
        if _is_error_payload(payload):
            return HookEvent(
                state=PetState.FAILED,
                message="ERR!",
                agent_busy=True,
                source=source,
                trigger="PostToolUse:error",
            )
        return HookEvent(
            state=PetState.CODING,
            message="",
            agent_busy=True,
            source=source,
            trigger="PostToolUse",
        )

    if event_name == "Stop":
        if _is_error_payload(payload):
            return HookEvent(
                state=PetState.FAILED,
                message="Stopped!",
                agent_busy=False,
                source=source,
                trigger="Stop:error",
            )
        return HookEvent(
            state=PetState.REVIEW,
            message="LGTM!",
            agent_busy=False,
            source=source,
            trigger="Stop",
        )

    return None


def save_state_snapshot(path: Path, snapshot: StateSnapshot) -> None:
    """Write state snapshot atomically via a temporary file in the same directory."""
    body = json.dumps(snapshot.to_dict(), indent=2)
    atomic_write_text(
        path,
        body,
        dir_mode=0o700,
        file_mode=0o600,
        prefix=".state-",
        suffix=".tmp",
    )


def load_state_snapshot(path: Path) -> StateSnapshot | None:
    """Read state snapshot from disk, returning None if absent or invalid."""
    try:
        reject_symlink_ancestors(path.parent)
        raw_text, _st = read_regular_file_text(path, max_bytes=MAX_STATE_FILE_BYTES)
        raw = json.loads(raw_text)
        state = PetState(raw["state"])
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        KeyError,
        ValueError,
        TypeError,
        RecursionError,
    ):
        return None

    return StateSnapshot(
        state=state,
        message=sanitize_text(raw.get("message"), max_len=MAX_MESSAGE_LEN),
        agent_busy=bool(raw.get("agentBusy", False)),
        pet_id=_sanitize_pet_id(raw.get("petId")),
        source=sanitize_text(raw.get("source"), max_len=MAX_SOURCE_LEN),
        updated_at=sanitize_text(raw.get("updatedAt"), max_len=MAX_UPDATED_AT_LEN),
        trigger=sanitize_text(raw.get("trigger"), max_len=MAX_TRIGGER_LEN),
    )


def update_state_snapshot(
    path: Path,
    *,
    state: PetState | None = None,
    message: str | None = None,
    agent_busy: bool | None = None,
    pet_id: str | None = None,
    source: str,
    trigger: str | None = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> StateSnapshot:
    """Read-modify-write state.json under a cross-process lock, preserving unspecified fields."""
    lock_path = path.parent / STATE_LOCK_FILENAME
    with advisory_file_lock(
        lock_path,
        timeout_s=lock_timeout_s,
        dir_mode=0o700,
        file_mode=0o600,
    ):
        prev = load_state_snapshot(path)
        raw_message = message if message is not None else (prev.message if prev else "")
        raw_trigger = trigger if trigger is not None else (prev.trigger if prev else "")
        raw_pet_id = pet_id if pet_id is not None else (prev.pet_id if prev else DEFAULT_PET_ID)
        snapshot = StateSnapshot(
            state=state if state is not None else (prev.state if prev else PetState.IDLE),
            message=sanitize_text(raw_message, max_len=MAX_MESSAGE_LEN),
            agent_busy=(
                agent_busy if agent_busy is not None else (prev.agent_busy if prev else False)
            ),
            pet_id=_sanitize_pet_id(raw_pet_id),
            source=sanitize_text(source, max_len=MAX_SOURCE_LEN),
            updated_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            trigger=sanitize_text(raw_trigger, max_len=MAX_TRIGGER_LEN),
        )
        save_state_snapshot(path, snapshot)
        return snapshot


def _post_loopback_event(
    port: int,
    payload: dict,
    *,
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S,
    token: str | None = None,
) -> None:
    """Best-effort raw-socket HTTP/1.1 POST /event to 127.0.0.1, draining the response."""
    if timeout_s <= 0:
        return
    safe_port = port if 1 <= port <= 65535 else DEFAULT_BRIDGE_PORT
    body = json.dumps(payload).encode("utf-8")
    header_lines = [
        "POST /event HTTP/1.1",
        f"Host: 127.0.0.1:{safe_port}",
        "Content-Type: application/json",
        f"Content-Length: {len(body)}",
    ]
    if token and token.isascii() and "\r" not in token and "\n" not in token:
        header_lines.append(f"Authorization: Bearer {token}")
    header_lines.append("Connection: close")

    deadline = time.monotonic() + timeout_s
    try:
        request_bytes = ("\r\n".join(header_lines) + "\r\n\r\n").encode("ascii") + body
        with socket.create_connection((b"127.0.0.1", safe_port), timeout=timeout_s) as sock:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            sock.settimeout(remaining)
            sock.sendall(request_bytes)
            received = 0
            while received < MAX_BRIDGE_RESPONSE_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                chunk = sock.recv(min(4096, MAX_BRIDGE_RESPONSE_BYTES - received))
                if not chunk:
                    break
                received += len(chunk)
    except (OSError, ValueError, OverflowError):
        pass


def dispatch_hook_stdin(
    raw_stdin: str,
    *,
    port: int = DEFAULT_BRIDGE_PORT,
    state_file: Path | None = None,
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S,
) -> bool:
    """Parse hook stdin, persist state snapshot, and best-effort notify local bridge."""
    if (
        not isinstance(raw_stdin, str)
        or len(raw_stdin.encode("utf-8", errors="replace")) > MAX_HOOK_STDIN_BYTES
    ):
        return False
    try:
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except (json.JSONDecodeError, RecursionError):
        return False
    if not isinstance(payload, dict):
        return False

    hook_event = map_hook_payload(payload)
    if hook_event is None:
        return False

    budget = max(0.0, timeout_s)
    deadline = time.monotonic() + budget
    lock_timeout_s = min(MAX_HOOK_LOCK_TIMEOUT_S, budget * 0.5)

    target_file = state_file or default_state_file()
    with contextlib.suppress(OSError):
        update_state_snapshot(
            target_file,
            state=hook_event.state,
            message=hook_event.message,
            agent_busy=hook_event.agent_busy,
            source=hook_event.source,
            trigger=hook_event.trigger,
            lock_timeout_s=lock_timeout_s,
        )

    token = read_bridge_token(default_bridge_token_file(target_file))
    remaining = deadline - time.monotonic()
    if remaining > 0:
        _post_loopback_event(
            port,
            {
                "state": hook_event.state.value,
                "message": hook_event.message,
                "agentBusy": hook_event.agent_busy,
                "source": hook_event.source,
                "trigger": hook_event.trigger,
            },
            timeout_s=remaining,
            token=token,
        )
    return True
