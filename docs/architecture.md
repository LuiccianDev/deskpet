# Architecture

`deskpet` separates domain rules, asset discovery, Antigravity event bridging, theme resolution, safe file I/O, safe plugin installation/uninstallation, Qt rendering, and image conversion into eleven focused modules under `src/deskpet/`, plus an optional standalone Antigravity plugin under `plugin/` (manifest, hooks, scripts, sidecar, and `assets/` logo), all bundled into wheels under `deskpet/_bundled/plugin/`.

| Module | Responsibility | External Dependencies |
| :--- | :--- | :--- |
| `models.py` | `PetState` enum, `ANIMATIONS` timing table, atlas geometry (`1536x2288`, `8x11` cells of `192x208`), and bounded `load_manifest()` validation (≤64 KiB, `SAFE_ID_RE`, control characters, recursive JSON, variants). | Standard library only |
| `registry.py` | `discover_pets()`, `validate_pack()`, and `default_pets_dir()` (`DESKPET_PETS_DIR` > `_bundled/pets` > editable checkout `pets/`) with duplicate-ID, control-character, symlink/junction, `WEBP`-only, and 16 MiB / 16 M px limits. | Standard library (lazy `Pillow` for dimension checks) |
| `behavior.py` | Pure Qt-free `PetController` state machine handling clicks, fast-drag startle/recovery, boundary-clamped walking, `agent_busy` gating, and weighted autonomous moods. | Standard library only |
| `hooks.py` | `map_hook_payload()`, sanitized 2 MiB bounded UTF-8 stdin handling, atomic `state.json` persistence through `fs_safety`, and non-blocking `dispatch_hook_stdin()`. | Standard library only |
| `bridge.py` | `BridgeServer` running a `127.0.0.1`-only `ThreadingHTTPServer` (`/health`, `/event`, `/character`, `/shutdown`) with RFC 9112 framing/chunked validation, keep-alive, per-session bearer tokens, strict `Host`/`Origin`/`Sec-Fetch-Site` and CSP/security headers, 16 KiB payload caps, bounded body draining, socket timeouts, worker limits, and exclusive port binding. | Standard library only |
| `theme.py` | Read-only Antigravity Appearance theme resolver (`IdeTheme`, `load_ide_theme()`, `bubble_colors()`, `build_menu_stylesheet()`) with `(mtime_ns, st_size)` caching and light-contrast guards. | Standard library only |
| `fs_safety.py` | Shared safe file I/O: cross-process advisory locking, atomic private writes (`0700` dirs / `0600` files), bounded regular-file reads, and symlink/junction rejection for state, theme, token, pack assets, plugin staging, and export files. | Standard library only |
| `uninstall.py` | Safe, idempotent `deskpet uninstall-plugin` domain (`UninstallReport`, `uninstall_plugin()`) with ownership verification, symlink containment, and lock retries. | Standard library only |
| `ui.py` | `PetWindow` frameless transparent `QWidget` rendering spritesheet frames with on-demand active-row/variant loading and clipped decoding, multi-monitor walking, speech bubbles, dynamic context menus, minimal redundant state writes, and thread-safe Qt signals from `BridgeServer`. | `PySide6-Essentials` |
| `spritesheet.py` | Vectorized perimeter flood-fill background removal, 1px JPEG halo defringing, parallel cell processing and WebP encoding, configurable `--webp-method`, and symlink-safe atomic WebP export driven by `ANIMATIONS`. | `Pillow`, `NumPy` (optional `tools` extra) |
| `cli.py` | Argparse CLI entrypoint (`deskpet`, `list`, `validate`, `hook`, `install-plugin`, `uninstall-plugin`, `convert`) with package-first `_bundled/` resolution, atomic plugin staging, and lazy imports for `ui` and `spritesheet`. | Standard library (lazy imports for `ui` and `spritesheet`) |

## Decoupled Event Flow

```text
Antigravity Hook (stdin JSON)
  -> python -S plugin/scripts/run_hook.py   (standalone, stdlib only; no deskpet import)
     |-- 1. Atomic write: ~/.deskpet/state.json  (read by optional Sidecar)
     '-- 2. Best-effort POST 127.0.0.1:47890/event (read by PetWindow if running)
```

`deskpet hook` in `cli.py` uses the same payload mapping and `deskpet.hooks.dispatch_hook_stdin()` path; the standalone runner mirrors it without importing `deskpet` so Antigravity hook startup stays minimal.

## Key Design Boundaries

1. **Single source of truth (`models.py`):** Row indices, state names, and frame durations live once in `ANIMATIONS`. Neither `ui.py` nor `spritesheet.py` duplicates animation tables.
2. **Headless-testable logic (`behavior.py`, `hooks.py`, `bridge.py`, `theme.py`, `uninstall.py`, `fs_safety.py`):** Core state transitions, hook mapping, HTTP bridge handling, theme resolution, safe file I/O, and plugin uninstallation run without Qt imports, allowing CI on Linux and Windows to test them without a display server.
3. **Failure isolation across layers:** Hooks always exit `0` within 200 ms when `deskpet` is closed; `BridgeServer` disables itself without crashing if the port is occupied; the sidecar serves `state.json` cleanly when `deskpet` is offline.
4. **Minimal runtime footprint:** Installing `deskpet` pulls only `PySide6-Essentials`; `Pillow` and `NumPy` are isolated behind `deskpet[tools]` and imported lazily inside `validate_pack()` and `deskpet convert`.
