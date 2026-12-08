---
name: antigravity-windows-hooks
description: >-
  Use when implementing, debugging, or auditing Antigravity lifecycle hooks,
  loopback HTTP bridges (127.0.0.1), or sidecars on Windows. Covers real
  camelCase hook payloads, fail-open UTF-8 stdin decoding, Windows file
  replacement retries, and localhost CSRF/TCP-RST protections.
---

# Antigravity Hooks & Windows Loopback Bridges

## 1. Real Antigravity Hook Payload Schema

Antigravity sends camelCase JSON fields on `stdin` (support snake_case only as fallback):

- Event name: `hookEventName` (fallback: `hook_event_name`)
- Tool name: `toolCall.name` or `toolName` (fallback: `tool_name`)
- Error / failure flags: `isError`, `toolResponse.isError`, or `terminationReason == "ERROR"`

## 2. Fail-Open Windows Hook Execution

Hooks must always exit `0` quickly (never block the agent turn):

- **UTF-8 `stdin` on Windows:** `sys.stdin.read()` uses `cp1252` unless `PYTHONUTF8=1` and crashes with `UnicodeDecodeError` on UTF-8 bytes (`0x81`, `0x8D`, `0x8F`, `0x90`, `0x9D`). Read `sys.stdin.buffer.read().decode("utf-8", errors="replace")` (with `sys.stdin.read()` fallback for `io.StringIO` in tests).
- **Atomic state writes under concurrent readers:** `os.replace()` can raise `PermissionError` (`WinError 5` / `32`) when a sidecar or watcher polls the target file. Wrap in a short bounded retry (e.g., 3 attempts, 10 ms backoff) and swallow/log safely.
- **HTTP client errors:** Catch `OSError`, `TimeoutError`, `http.client.HTTPException`, and `ValueError` so a closed or malformed bridge never produces a non-zero exit code.

## 3. Hardened `127.0.0.1` HTTP Bridge (`http.server`)

- **No port hijacking on Windows:** `ThreadingHTTPServer` defaults to `allow_reuse_address = True`, allowing a second process to bind the same port on Windows. Subclass with `allow_reuse_address = False`.
- **CSRF & DNS-rebinding checks:** Validate `Host` (`127.0.0.1:<port>` or `localhost:<port>`), reject non-local `Origin`, reject cross-site `Sec-Fetch-Site` (`cross-site` / `none` when browser-initiated), and require `Content-Type: application/json` so `<form>` / `no-cors` simple requests are blocked.
- **Avoid `WinError 10054` (TCP RST) on early errors:** When returning `400`/`403`/`413`/`415` before reading the request body, drain bounded small bodies (`<= 64 KiB`), send `Connection: close`, and set `self.close_connection = True`.
