# Antigravity Integration Guide

`deskpet` connects to Google Antigravity through three independent layers. Each layer works without the others:

| Mode | Active Pieces | Behavior |
| :--- | :--- | :--- |
| Desktop only | `deskpet` | Runs standalone with autonomous walking, mouse reactions, and right-click pet switching. Pass `--no-bridge` to skip opening the local HTTP port. |
| Hooks + Desktop (no sidecar) | `hooks.json` + `deskpet` | Antigravity lifecycle hooks update `deskpet` live on `127.0.0.1:47890` and write `~/.deskpet/state.json`. No sidebar panel is installed. |
| Hooks + Sidecar (desktop closed) | `hooks.json` + `sidecars/deskpet` | Hooks persist `~/.deskpet/state.json` and exit `0` immediately when `deskpet` is closed. The sidecar panel stays live and lets you click **Launch Desktop Pet** anytime. |
| Full integration | `hooks.json` + `sidecars/deskpet` + `deskpet` | Both the Antigravity `aux_pane` sidecar and the floating `PySide6-Essentials` pet stay synced via `state.json` and the loopback bridge. |

## Installing the Plugin

Run one of the commands below after installing `deskpet` (or via `.\scripts\deskpet.ps1` in a local checkout):

```powershell
# Install hooks + optional sidecar panel
deskpet install-plugin

# Install only lifecycle hooks (skip the sidecar panel)
deskpet install-plugin --without-sidecar
```

By default, `install-plugin` installs into `~/.gemini/config/plugins/deskpet/` (reading from `./plugin` or the wheel-bundled `_bundled/plugin`) and rewrites `hooks.json` and `sidecar.json` to point directly to your current Python executable.

To enable or inspect the plugin, open **Customizations** in Antigravity and restart Antigravity if `hooks.json` was added for the first time.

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

## Security and Isolation

- `BridgeServer` binds strictly to `127.0.0.1` with `allow_reuse_address = False` and rejects payloads larger than 16 KiB (`413`).
- `deskpet hook` uses a 200 ms HTTP timeout and always returns exit code `0` so Antigravity never blocks when `deskpet` is closed.
- No hook payload or status text is injected into the AI model prompt (zero context tokens).
