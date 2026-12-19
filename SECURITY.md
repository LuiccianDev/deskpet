# Security Policy

## Supported Versions

Security fixes are applied to the active development branch (`master`) and the latest `0.1.x` release.

| Version | Supported |
| :--- | :--- |
| `0.1.x` (`master`) | Yes |
| `< 0.1.0` | No |

## Security Architecture

`deskpet` is designed to run locally with minimal attack surface:

- **Safe local file I/O (`deskpet.fs_safety`):** Shared primitives provide cross-process advisory locking (default 5 s timeout, caller-scoped limits for hooks), atomic private writes (`0700` directories / `0600` files on POSIX), bounded regular-file reads, and symlink/junction rejection. They are used for `state.json`, bridge bearer tokens, theme files, manifests and pack assets, plugin install/uninstall staging, and spritesheet exports.
- **Loopback-only HTTP bridge (`BridgeServer`):** Binds exclusively to `127.0.0.1` with `allow_reuse_address = False`, enforces RFC 9112 framing and chunked-body validation, socket timeouts, capped worker threads, and strict exact bound-port `Host`/`Origin` (`http` only) and `Sec-Fetch-Site` (`same-origin`/`none`) checks. Mutating endpoints require per-session bearer tokens; responses emit strict browser security headers (`X-Frame-Options: DENY`, `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`), and oversized payloads are rejected (`> 16 KiB` body / `> 64 KiB` drain) to prevent unauthorized local control, CSRF, and DNS-rebinding attacks.
- **Optional Antigravity sidecar (`SidecarHandler`):** Binds exclusively to `127.0.0.1` with `allow_reuse_address = False`, applies RFC 9112 framing/bounded-body handling, and rejects oversized payloads. It relaxes `Host` port checks so IDE loopback proxies (including HTTPS loopback origins) can forward requests, and allows cross-site `GET /` bounded by a CSP `frame-ancestors` allowlist (`'self'`, loopback HTTP/HTTPS origins, IDE webview schemes `vscode-webview:`, `vscode-file:`, `antigravity:`, plus optional validated entries via `DESKPET_FRAME_ANCESTORS`). All `/api/*` endpoints enforce same-origin `Sec-Fetch-Site`, loopback `Origin` matching `Host`'s port, and per-session bearer token authentication. Note that `SIDECAR_TOKEN` embedded in `plugin/sidecars/deskpet/index.html` is a browser CSRF defense rather than multi-user loopback isolation; future host-injected secret hardening can replace it if Antigravity adds support.
- **Fail-open hook execution:** `deskpet hook` and `plugin/scripts/run_hook.py` decode `stdin` as UTF-8 with replacement, bound payload reads to `2 MiB`, strip ANSI/control characters and truncate mapped fields, and exit `0` on transport or state errors so agent turns are never blocked.
- **Pack and converter containment:** `deskpet.registry` rejects symlinks/junctions, control characters, unsafe IDs, and malformed manifests (≤64 KiB), and accepts only `WEBP` pack atlases within 16 MiB and 16 million pixels. `deskpet convert` accepts only `WEBP`/`PNG`/`JPEG` inputs within 50 MiB and 40 million pixels, with Pillow format and pixel limits enabled; all exports use symlink-safe atomic writes.

## Reporting a Vulnerability

Do not open a public GitHub issue for unpatched security vulnerabilities.

Instead, report vulnerabilities privately through GitHub Security Advisories on the repository (or contact `@LuiccianDev` directly with steps to reproduce, affected version, and impact). You can expect an initial acknowledgment within 72 hours and a coordinated fix before public disclosure.
