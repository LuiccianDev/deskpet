"""Standalone minimal-import Antigravity lifecycle hook runner for deskpet."""

import errno
import json
import os
import socket
import sys
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

DEFAULT_BRIDGE_PORT = 47890
DEFAULT_HOOK_TIMEOUT_S = 0.2
MAX_HOOK_LOCK_TIMEOUT_S = 0.05
LOCK_POLL_INTERVAL_S = 0.005
STATE_LOCK_FILENAME = ".state.lock"
MAX_BRIDGE_RESPONSE_BYTES = 64 * 1024
MAX_HOOK_STDIN_BYTES = 2 * 1024 * 1024
_READ_CHUNK_BYTES = 65536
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


def _is_allowed_macos_symlink(path):
    if sys.platform == "darwin" and path in ("/var", "/etc", "/" + "tmp"):
        try:
            return os.path.realpath(path) == "/private/" + os.path.basename(path)
        except OSError:
            return False
    return False


def _verify_and_harden_dir(path, mode=0o700):
    if _is_link(path):
        return False
    if os.name == "posix":
        fl = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            fd = os.open(path, fl)
        except OSError:
            return False
        try:
            st = os.fstat(fd)
            if (st.st_mode & 0o170000) != 0o040000:
                return False
            if (st.st_mode & 0o7777) != mode and hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
        except OSError:
            return False
        finally:
            try:  # noqa: SIM105
                os.close(fd)
            except OSError:  # noqa: S110
                pass
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return (st.st_mode & 0o170000) == 0o040000


def _try_lock(fd):
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                return False
            raise
    if msvcrt is not None:  # pragma: no cover - Windows
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                return False
            raise
    return True  # pragma: no cover - unsupported platform fallback


def _unlock(fd):
    if fcntl is not None:
        try:  # noqa: SIM105
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:  # noqa: S110
            pass
    elif msvcrt is not None:  # pragma: no cover - Windows
        try:  # noqa: SIM105
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:  # noqa: S110
            pass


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
        chunks = []
        total = 0
        cap = limit + 1
        while total < cap:
            chunk = os.read(fd, min(_READ_CHUNK_BYTES, cap - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return None if total > limit else b"".join(chunks).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        try:  # noqa: SIM105
            os.close(fd)
        except OSError:  # noqa: S110
            pass


def _write_state(state_dir, event, lock_timeout_s=MAX_HOOK_LOCK_TIMEOUT_S):
    cur = os.path.abspath(state_dir)
    while True:
        par = os.path.dirname(cur)
        if par == cur:
            break
        if _is_link(cur) and not _is_allowed_macos_symlink(cur):
            return
        cur = par
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    if not _verify_and_harden_dir(state_dir, 0o700):
        return
    lock_path = os.path.join(state_dir, STATE_LOCK_FILENAME)
    if _is_link(lock_path):
        return
    lock_fl = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    lock_fd = os.open(lock_path, lock_fl, 0o600)
    locked = False
    try:
        lock_st = os.fstat(lock_fd)
        if (lock_st.st_mode & 0o170000) != 0o100000:
            return
        if os.name == "posix" and hasattr(os, "fchmod"):
            try:  # noqa: SIM105
                os.fchmod(lock_fd, 0o600)
            except OSError:  # noqa: S110
                pass
        lock_deadline = time.monotonic() + max(0.0, lock_timeout_s)
        while True:
            if _try_lock(lock_fd):
                locked = True
                break
            remaining = lock_deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(LOCK_POLL_INTERVAL_S, remaining))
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
            except (ValueError, TypeError, RecursionError):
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
            written = 0
            total = len(data)
            while written < total:
                n = os.write(fd, data[written:])
                if n <= 0:
                    raise OSError("short write")
                written += n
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
    finally:
        if locked:
            _unlock(lock_fd)
        try:  # noqa: SIM105
            os.close(lock_fd)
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
        budget = DEFAULT_HOOK_TIMEOUT_S
        deadline = time.monotonic() + budget
        port = _parse_port(sys.argv[1:] if argv is None else argv)
        base = os.environ.get("DESKPET_DATA_DIR", "").strip()
        state_dir = base if base else os.path.join(os.path.expanduser("~"), ".deskpet")
        lock_timeout_s = min(MAX_HOOK_LOCK_TIMEOUT_S, budget * 0.5)
        try:  # noqa: SIM105
            _write_state(state_dir, event, lock_timeout_s=lock_timeout_s)
        except OSError:  # noqa: S110
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 0
        tok = (_read_reg(os.path.join(state_dir, "bridge.token"), 4096) or "").strip()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 0
        auth = ""
        if tok and tok.isascii() and "\r" not in tok and "\n" not in tok:
            auth = f"Authorization: Bearer {tok}\r\n"
        body = json.dumps(event).encode("utf-8")
        hdrs = (
            f"POST /event HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            f"{auth}Connection: close\r\n\r\n"
        ).encode("ascii") + body
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 0
        with socket.create_connection((b"127.0.0.1", port), timeout=remaining) as sock:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return 0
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
