# Antigravity Integration Guide

`deskpet` connects to Google Antigravity through three independent layers. Each layer works without the others:

| Mode | Active Pieces | Behavior |
| :--- | :--- | :--- |
| Desktop only | `deskpet` | Runs standalone with autonomous walking, mouse reactions, and right-click pet switching. Pass `--no-bridge` to skip opening the local HTTP port. |
| Hooks + Desktop (no sidecar) | `hooks.json` + `deskpet` | Antigravity lifecycle hooks update `deskpet` live on `127.0.0.1:47890` and write `~/.deskpet/state.json`. No sidebar panel is installed. |
| Hooks + Sidecar (desktop closed) | `hooks.json` + `sidecars/deskpet` | Hooks persist `~/.deskpet/state.json` and exit `0` immediately when `deskpet` is closed. The sidecar panel stays live and lets you click **Release to Desktop** anytime. |
| Full integration | `hooks.json` + `sidecars/deskpet` + `deskpet` | Both the Antigravity `aux_pane` sidecar and the floating `PySide6-Essentials` pet stay synced via `state.json` and the loopback bridge, with **Release to Desktop** / **Recall to Panel** switching so the pet is never duplicated. |

## Installing the Plugin

Run one of the commands below after installing `deskpet` (or via `.\scripts\deskpet.ps1` in a local checkout):

```powershell
# Install hooks + optional sidecar panel
deskpet install-plugin

# Install only lifecycle hooks (skip the sidecar panel)
deskpet install-plugin --without-sidecar
```

By default, `install-plugin` installs into `~/.gemini/config/plugins/deskpet/` (reading from the wheel-bundled `_bundled/plugin` first, then the editable checkout `plugin/` directory; pass `--plugin-src DIR` and `--pets-dir DIR` to override explicitly), copies `plugin.json`, `assets/` (the plugin logo referenced by the `logo` field), `scripts/`, `hooks.json`, and `sidecars/` via symlink-safe atomic staging, and rewrites `hooks.json` and `sidecar.json` to point directly to your current Python executable.

The `logo` field in `plugin.json` must be a path relative to the plugin directory ending in `.png`, `.svg`, `.jpg`, `.jpeg`, or `.webp`; the shipped plugin uses a square `assets/logo.webp`.

To enable or inspect the plugin, open **Customizations** in Antigravity and restart Antigravity if `hooks.json` was added for the first time. Because `server.py` caches `index.html` in memory on startup, reload the Antigravity window (**Reload Window**) after re-running `deskpet install-plugin` to pick up sidecar UI changes.

## Hook-to-State Mapping

| Antigravity Hook | Condition | `deskpet` State | Pauses Autonomous Mood? |
| :--- | :--- | :--- | :--- |
| `SessionStart` | Any | `waving` (`Hi~!`) | No |
| `PreInvocation` | Any | `waiting` (`Thinking...`) | Yes |
| `PreToolUse` | Command tool | `coding` (`Running...`) | Yes |
| `PreToolUse` | Other tools | `coding` (`Coding...`) | Yes |
| `PostToolUse` | Tool error (`is_error` / `isError`) | `failed` (`ERR!`) | Yes |
| `PostToolUse` | Success | `coding` | Yes |
| `PostInvocation` | Any | `idle` | No |
| `Stop` | Error | `failed` (`Stopped!`) | No |
| `Stop` | Success | `review` (`LGTM!`) | No |

## Configuration Environment Variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `DESKPET_PORT` | `47890` | Loopback port (`127.0.0.1`) used by `BridgeServer`, `deskpet hook`, and the sidecar. |
| `DESKPET_DATA_DIR` | `~/.deskpet` | Directory where `state.json` is stored atomically. |
| `DESKPET_PETS_DIR` | `./pets` or `_bundled/pets` | Pet packs directory read by the sidecar and desktop launcher. |
| `DESKPET_THEME_FILE` | Platform Antigravity `app_storage.json` | Optional override path for Antigravity Appearance theme detection. |
| `ANTIGRAVITY_SIDECAR_WEB_PORT` | `47910` (fallback `PORT`) | Loopback port bound by `plugin/sidecars/deskpet/server.py`. |

## Theme Sync

`deskpet.theme.load_ide_theme()` reads Antigravity's `app_storage.json` (`theme-preset-dark`, `theme-preset-light`, `hubSurfaceBackgroundColor`, and custom color overrides) read-only with an `(mtime_ns, st_size)` cache, falling back safely to `#18191c` / `#e4e6eb` / `#4da8da` (`Default`) if missing or malformed. Both the sidecar panel (`Control` / `Stage` tabs and `Aurora` shader) and the floating Qt window (speech bubble and `QMenu`) follow the active theme automatically.

To avoid a flash of default colors on first paint, `GET /` on the sidecar returns `index.html` with the active theme already baked in (`--ide-bg`, `--ide-fg`, `--ide-accent`, and the initial `ideTheme` object). The values are injected only when `background`, `foreground`, and `accent` are valid `#rrggbb` colors; otherwise the unmodified page is served. The page keeps polling `GET /api/status` to apply later theme changes live.

## Sidecar & Bridge Endpoints

| Surface | Endpoint | Purpose |
| :--- | :--- | :--- |
| Sidecar | `GET /api/status` | Returns `desktopRunning`, `snapshot`, `theme`, and discovered `pets`. |
| Sidecar | `GET /api/config` | Returns cell dimensions and `ANIMATIONS` timing metadata. |
| Sidecar | `GET /api/sprite/<petId>` | Serves validated `spritesheet.webp` bytes for the selected pack. |
| Sidecar | `POST /api/character` | Updates `state.json` and forwards `/character` to the desktop bridge. |
| Sidecar | `POST /api/state` | Updates `state.json` and forwards `/event` to the desktop bridge. |
| Sidecar | `POST /api/launch` | Launches `deskpet` silently (`pythonw.exe` + `CREATE_NO_WINDOW` on Windows) with a 3.0s cooldown. |
| Sidecar | `POST /api/recall` | Calls `POST /shutdown` on the desktop bridge to dock the pet back to the panel. |
| Desktop Bridge | `POST /shutdown` | Invokes `BridgeCallbacks.on_quit` to close `PetWindow` cleanly from the Qt thread. |

## Security and Isolation

- `BridgeServer` binds strictly to `127.0.0.1` with `allow_reuse_address = False` and rejects payloads larger than 16 KiB (`413`).
- `deskpet hook` uses a 200 ms HTTP timeout and always returns exit code `0` so Antigravity never blocks when `deskpet` is closed.
- No hook payload or status text is injected into the AI model prompt (zero context tokens).

## Uninstalling

Remove the Antigravity plugin, local state, and Python package cleanly in order (without touching your system Python installation or a repository `.venv`):

1. **Remove the Antigravity plugin and local state:**

   ```powershell
   deskpet uninstall-plugin --purge-state
   ```

   `uninstall-plugin` stops the floating pet if running, verifies `plugin.json` belongs to `deskpet`, deletes `hooks.json` first, and removes the plugin directory. If Antigravity is currently holding a file lock on `sidecars/` (exit code `2`), reload the Antigravity window (**Reload Window**) and rerun `deskpet uninstall-plugin`.

2. **Remove the Python package:**

   ```powershell
   # If installed with uv:
   uv tool uninstall deskpet

   # If installed inside a dedicated venv with pip:
   pip uninstall deskpet
   ```

   Reload Antigravity after uninstalling so hooks and sidecar tabs disappear from the IDE.
