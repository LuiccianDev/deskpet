# Security Policy

## Supported Versions

Security fixes are applied to the active development branch (`master`) and the latest `0.1.x` release.

| Version | Supported |
| :--- | :--- |
| `0.1.x` (`master`) | Yes |
| `< 0.1.0` | No |

## Security Architecture

`deskpet` is designed to run locally with minimal attack surface:

- **Loopback-only HTTP bridge:** `BridgeServer` binds exclusively to `127.0.0.1` with `allow_reuse_address = False`, validates `Host`, `Origin`, `Sec-Fetch-Site`, and `Content-Type: application/json`, and rejects oversized payloads (`> 64 KiB`) to prevent CSRF and DNS-rebinding attacks.
- **Fail-open hook execution:** `deskpet hook` and `plugin/scripts/run_hook.py` decode `stdin` as UTF-8 with replacement, bound payload reads, and exit `0` on transport or state errors so agent turns are never blocked.
- **Pack containment:** `deskpet.registry` resolves `pets/<id>/` assets within each pack root and rejects path traversal, invalid dimensions, or malformed `pet.json` manifests.

## Reporting a Vulnerability

Do not open a public GitHub issue for unpatched security vulnerabilities.

Instead, report vulnerabilities privately through GitHub Security Advisories on the repository (or contact `@LuiccianDev` directly with steps to reproduce, affected version, and impact). You can expect an initial acknowledgment within 72 hours and a coordinated fix before public disclosure.
