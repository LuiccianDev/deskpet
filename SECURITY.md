# Security Policy

## Supported Versions

Security fixes are applied to the active development branch (`master`) and the latest `0.1.x` release.

| Version | Supported |
| :--- | :--- |
| `0.1.x` (`master`) | Yes |
| `< 0.1.0` | No |

## Security Architecture

`deskpet` is designed to run locally with minimal attack surface:

- **Loopback-only HTTP bridge (`BridgeServer`):** Binds exclusively to `127.0.0.1` with `allow_reuse_address = False`, requires per-session bearer tokens on mutating endpoints, enforces exact bound-port `Host`/`Origin` (`http` only) and `Sec-Fetch-Site` (`same-origin`/`none`) checks, emits strict browser security headers (`X-Frame-Options: DENY`, `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`), and rejects oversized payloads (`> 16 KiB` body / `> 64 KiB` drain) to prevent unauthorized local control, CSRF, and DNS-rebinding attacks.
- **Optional Antigravity sidecar (`SidecarHandler`):** Also binds exclusively to `127.0.0.1` with `allow_reuse_address = False` and rejects oversized payloads, but relaxes `Host` port checks so IDE loopback proxies can forward requests, and allows cross-site `GET /` bounded by a CSP `frame-ancestors` allowlist (`'self'`, loopback HTTP/HTTPS origins, IDE webview schemes `vscode-webview:`, `vscode-file:`, `antigravity:`, plus optional validated entries via `DESKPET_FRAME_ANCESTORS`). All `/api/*` endpoints still enforce same-origin `Sec-Fetch-Site`, loopback `Origin` matching `Host`'s port, and per-session bearer token authentication. Note that `SIDECAR_TOKEN` embedded in `plugin/sidecars/deskpet/index.html` is a browser CSRF defense rather than multi-user loopback isolation; future host-injected secret hardening can replace it if Antigravity adds support.
- **Fail-open hook execution:** `deskpet hook` and `plugin/scripts/run_hook.py` decode `stdin` as UTF-8 with replacement, bound payload reads, and exit `0` on transport or state errors so agent turns are never blocked.
- **Pack containment:** `deskpet.registry` resolves `pets/<id>/` assets within each pack root and rejects path traversal, invalid dimensions, or malformed `pet.json` manifests.

## Reporting a Vulnerability

Do not open a public GitHub issue for unpatched security vulnerabilities.

Instead, report vulnerabilities privately through GitHub Security Advisories on the repository (or contact `@LuiccianDev` directly with steps to reproduce, affected version, and impact). You can expect an initial acknowledgment within 72 hours and a coordinated fix before public disclosure.
