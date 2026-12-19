"""Standalone minimal-import Antigravity lifecycle hook runner for deskpet."""

import json
import os
import socket
import sys
import time

DEFAULT_BRIDGE_PORT = 47890
DEFAULT_HOOK_TIMEOUT_S = 0.2
MAX_HOOK_STDIN_BYTES = 2 * 1024 * 1024
MAX_BRIDGE_RESPONSE_BYTES = 64 * 1024
_SIMPLE = {
    "SessionStart": ("waving", "Hi~!", False),
    "PreInvocation": ("waiting", "Thinking...", True),
    "PostInvocation": ("idle", "", False),
}


def _read_utf8_stdin(max_bytes=MAX_HOOK_STDIN_BYTES):
    if sys.stdin is None or max_bytes <= 0:
        return ""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        raw = buf.read(max_bytes + 1)
        return "" if not raw or len(raw) > max_bytes else raw.decode("utf-8", errors="replace")
    text = sys.stdin.read(max_bytes + 1)
    return "" if not text or len(text.encode("utf-8", errors="replace")) > max_bytes else text


def _parse_port(argv):
    explicit = None
    i, n = 0, len(argv) if argv else 0
    while i < n:
        arg = argv[i]
        if arg == "--port" and i + 1 < n:
            try:
                explicit = int(argv[i + 1])
            except ValueError:
                explicit = None
            i += 2
            continue
        if arg.startswith("--port="):
            try:
                explicit = int(arg[7:])
            except ValueError:
                explicit = None
        i += 1
    if explicit is not None:
        return explicit if 1 <= explicit <= 65535 else DEFAULT_BRIDGE_PORT
    raw = os.environ.get("DESKPET_PORT", "").strip()
    return int(raw) if raw.isdigit() and 1 <= int(raw) <= 65535 else DEFAULT_BRIDGE_PORT


def _clean(value, max_len):
    if not isinstance(value, str) or max_len <= 0:
        return ""
    if "\x1b" in value:
        out, i, n = [], 0, len(value)
        while i < n:
            ch = value[i]
            if ch == "\x1b" and i + 1 < n:
                nxt = value[i + 1]
                if nxt == "[":
                    j = i + 2
                    while j < n and "0" <= value[j] <= "?":
                        j += 1
                    while j < n and " " <= value[j] <= "/":
                        j += 1
                    if j < n and "@" <= value[j] <= "~":
                        i = j + 1
                        continue
                elif nxt == "]":
                    j = i + 2
                    while j < n and value[j] not in ("\x07", "\x1b"):
                        j += 1
                    if j < n and value[j] == "\x07":
                        i = j + 1
                        continue
                    i = j + 2 if j + 1 < n and value[j : j + 2] == "\x1b\\" else i + 2
                    continue
                if "@" <= nxt <= "Z" or "\\" <= nxt <= "_":
                    i += 2
                    continue
            out.append(ch)
            i += 1
        value = "".join(out)
    s = "".join(
        c for c in value if not (ord(c) <= 0x1F or 0x7F <= ord(c) <= 0x9F or c in "\u2028\u2029")
    ).strip()
    return s[:max_len].strip() if len(s) > max_len else s


def _is_err(p):
    if p.get("is_error") or p.get("isError") or p.get("error"):
        return True
    if str(p.get("terminationReason") or "").upper() == "ERROR":
        return True
    for k in ("tool_response", "toolResponse"):
        r = p.get(k)
        if isinstance(r, dict) and (r.get("isError") or r.get("error")):
            return True
    return False


def map_hook_payload(p):
    ev = p.get("hookEventName") or p.get("hook_event_name") or p.get("event")
    if not isinstance(ev, str) or not ev:
        return None
    src = f"hook:{ev}"
    if ev in _SIMPLE:
        st, msg, busy = _SIMPLE[ev]
        return {"state": st, "message": msg, "agentBusy": busy, "source": src, "trigger": ev}
    if ev == "PreToolUse":
        tool = _clean(p.get("tool_name") or p.get("toolName"), 128)
        if not tool and isinstance(p.get("toolCall"), dict):
            tool = _clean(p["toolCall"].get("name"), 128)
        return {
            "state": "coding",
            "message": "Running..." if "command" in tool.lower() else "Coding...",
            "agentBusy": True,
            "source": src,
            "trigger": _clean(f"PreToolUse:{tool}" if tool else "PreToolUse", 160),
        }
    if ev == "PostToolUse":
        if _is_err(p):
            return {
                "state": "failed",
                "message": "ERR!",
                "agentBusy": True,
                "source": src,
                "trigger": "PostToolUse:error",
            }
        return {
            "state": "coding",
            "message": "",
            "agentBusy": True,
            "source": src,
            "trigger": "PostToolUse",
        }
    if ev == "Stop":
        if _is_err(p):
            return {
                "state": "failed",
                "message": "Stopped!",
                "agentBusy": False,
                "source": src,
                "trigger": "Stop:error",
            }
        return {
            "state": "review",
            "message": "LGTM!",
            "agentBusy": False,
            "source": src,
            "trigger": "Stop",
        }
    return None


def _is_link(path):
    isj = getattr(os.path, "isjunction", None)
    return os.path.islink(path) or bool(isj and isj(path))


def _read_reg(path, limit):
    if not hasattr(os, "O_NOFOLLOW") and _is_link(path):
        return None
    fl = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(path, fl)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if (st.st_mode & 0o170000) != 0o100000 or st.st_size > limit:
            return None
        raw = os.read(fd, limit + 1)
        return None if len(raw) > limit else raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        try:  # noqa: SIM105
            os.close(fd)
        except OSError:  # noqa: S110
            pass


def _write_state(state_dir, event):
    cur = os.path.abspath(state_dir)
    while True:
        par = os.path.dirname(cur)
        if par == cur:
            break
        if _is_link(cur) and not (
            sys.platform == "darwin" and cur in ("/var", "/etc", "/" + "tmp")
        ):
            return
        cur = par
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    if os.name == "posix":
        os.chmod(state_dir, 0o700)
    path = os.path.join(state_dir, "state.json")
    if _is_link(path):
        return
    pet_id = "ryu-chan"
    prev_raw = _read_reg(path, 65536)
    if prev_raw:
        try:
            prev = json.loads(prev_raw)
            if isinstance(prev, dict) and prev.get("petId"):
                pet_id = str(prev["petId"])
        except (ValueError, TypeError):
            pass
    data = json.dumps(
        {
            "state": event["state"],
            "message": event["message"],
            "agentBusy": event["agentBusy"],
            "petId": pet_id,
            "source": event["source"],
            "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "trigger": event["trigger"],
        },
        indent=2,
    ).encode("utf-8")
    fl = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    tmp = os.path.join(state_dir, f".state-{os.getpid()}-{time.time_ns()}.tmp")
    fd = os.open(tmp, fl, 0o600)
    try:
        if os.name == "posix" and hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        os.write(fd, data)
        os.close(fd)
        fd = -1
        for attempt in range(3):
            if _is_link(path):
                return
            try:
                os.replace(tmp, path)
                tmp = ""
                return
            except PermissionError:
                if attempt == 2:
                    return
                time.sleep(0.01)
    finally:
        if fd >= 0:
            try:  # noqa: SIM105
                os.close(fd)
            except OSError:  # noqa: S110
                pass
        if tmp:
            try:  # noqa: SIM105
                os.unlink(tmp)
            except OSError:  # noqa: S110
                pass


def main(argv=None):
    try:
        raw = _read_utf8_stdin()
        if not raw.strip():
            return 0
        payload = json.loads(raw)
        event = map_hook_payload(payload) if isinstance(payload, dict) else None
        if event is None:
            return 0
        port = _parse_port(sys.argv[1:] if argv is None else argv)
        base = os.environ.get("DESKPET_DATA_DIR", "").strip()
        state_dir = base if base else os.path.join(os.path.expanduser("~"), ".deskpet")
        try:  # noqa: SIM105
            _write_state(state_dir, event)
        except OSError:  # noqa: S110
            pass
        tok = (_read_reg(os.path.join(state_dir, "bridge.token"), 4096) or "").strip()
        auth = ""
        if tok and "\r" not in tok and "\n" not in tok:
            auth = f"Authorization: Bearer {tok}\r\n"
        body = json.dumps(event).encode("utf-8")
        hdrs = (
            f"POST /event HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            f"{auth}Connection: close\r\n\r\n"
        ).encode("ascii") + body
        deadline = time.monotonic() + DEFAULT_HOOK_TIMEOUT_S
        with socket.create_connection((b"127.0.0.1", port), timeout=DEFAULT_HOOK_TIMEOUT_S) as sock:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                sock.settimeout(remaining)
                sock.sendall(hdrs)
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
    except Exception:  # noqa: S110 - hook runner must always exit 0
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
