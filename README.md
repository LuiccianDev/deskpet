<div align="center">

<img src="https://raw.githubusercontent.com/LuiccianDev/deskpet/master/assets/Deskpet_gif.webp" alt="Deskpet animated preview" width="400" />

<h1>Deskpet</h1>
<p><em>Lightweight PySide6 desktop pet companion with data-driven sprite packs, Antigravity lifecycle hooks, and spritesheet tooling.</em></p>

[![PyPI](https://img.shields.io/pypi/v/deskpet)](https://pypi.org/project/deskpet/)
[![CI](https://github.com/LuiccianDev/deskpet/actions/workflows/ci.yml/badge.svg)](https://github.com/LuiccianDev/deskpet/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/LuiccianDev/deskpet)](https://github.com/LuiccianDev/deskpet/releases)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/LuiccianDev/deskpet/blob/master/LICENSE)

</div>

`deskpet` renders animated desktop companions using native `QPainter` on `PySide6-Essentials` (no Electron or WebView2 runtime), discovers character packs from `pets/`, and optionally syncs animations with Antigravity agent lifecycle hooks.

## Quickstart

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/) (or standard `pip`).

- **Try instantly without installing:** `uvx deskpet`
- **Install globally:** `uv tool install deskpet` (or `pip install deskpet`)
- **Launch without a console window (Windows):** `deskpetw` (included with `uv tool` / `pip`)
- **Connect with Antigravity:** `deskpet install-plugin`

To include the `deskpet convert` spritesheet conversion tools (`Pillow` and `NumPy`):

```powershell
uv tool install "deskpet[tools]"
# Or convert a sheet one-off without installing globally:
uvx --from "deskpet[tools]" deskpet convert sheet.png
```

Launch a specific character, disable autonomous moods, or run offline without the local HTTP bridge:

```powershell
deskpet --pet kitsune
deskpet --pet amber --no-auto
deskpet --no-bridge
```

## Capabilities

- **Low memory footprint:** Native `QPainter` rendering on `PySide6-Essentials` keeps runtime dependencies minimal.
- **Data-driven pet packs:** Discovers every `pets/<id>/pet.json` (`spriteVersionNumber: 2`) with boundary containment, symlink/junction rejection, strict ID/format/size validation, and `1536x2288` atlas validation.
- **Interactive behavior:** Autonomous walking and mood changes, click reactions, double-click focus mode, fast-drag startle response, and right-click pet switching.
- **Decoupled Antigravity integration:** Connects lifecycle hooks (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `PostInvocation`, `Stop`) over `127.0.0.1` and `~/.deskpet/state.json`, with an optional `aux_pane` sidecar panel, native Antigravity theme synchronization (`theme.py`), and seamless Undock/Dock switching (**Release to Desktop** / **Recall to Panel**). Each layer operates independently.
- **Hardened local I/O and loopback security:** Uses atomic symlink-safe file I/O (`deskpet.fs_safety`) for state, theme, tokens, manifests, plugin staging, and exports; the bridge and sidecar enforce per-session bearer tokens, strict `Host`/`Origin`/`Sec-Fetch-Site` checks, CSP/security headers, and bounded request bodies.
- **Spritesheet CLI:** `deskpet convert` slices `8x11` sheets, removes outer backgrounds via vectorized perimeter flood-fill, supports `--webp-method 0..6`, and exports `1536x2288` RGBA WebP atlases plus animated previews.

## Included Pets

| ID | Display Name | Description |
| :--- | :--- | :--- |
| `amber` | Amber | An orange-haired schoolgirl companion. |
| `aqua-maid` | Aqua Maid | A blue-haired chibi maid companion. |
| `ryu-chan` | Ryu-chan | A silver-haired dragon girl companion. |
| `kitsune` | Kitsune | A cheerful fox-girl companion. |
| `femme_soule` | Femme Soule | A pink-haired horned gothic companion. |

## Antigravity Integration

Install the decoupled Antigravity plugin into `~/.gemini/config/plugins/deskpet/`:

```powershell
# Hooks + optional sidecar panel
deskpet install-plugin

# Hooks only (no sidecar panel)
deskpet install-plugin --without-sidecar
```

The optional sidecar panel features a compact 2-tab layout (**Control** and **Stage**), a WebGL1 **Aurora** shader (`Aurora`, `Glow`, and `Solid` backdrop modes with `Character`, `IDE Theme`, and `Custom` palettes), live Antigravity theme synchronization (applied from the first paint, reading `%APPDATA%\Antigravity\app_storage.json` read-only on Windows, overridable via `DESKPET_THEME_FILE`), a companion strip with cached thumbnails, a focus timer (25/50-minute presets), quick tasks, swap-able widgets, a slash-command bar with timed reminders, and **Release to Desktop** / **Recall to Panel** controls so the companion never appears duplicated.

See the [Antigravity Integration Guide](https://github.com/LuiccianDev/deskpet/blob/master/docs/antigravity-integration.md) for independent operating modes, HTTP endpoints, port configuration (`--hook-port` / `DESKPET_PORT`), and troubleshooting.

## CLI Reference

| Command | Description |
| :--- | :--- |
| `deskpet [--pets-dir DIR] [--pet ID] [--no-auto] [--hook-port PORT] [--no-bridge]` | Launch the floating desktop pet window (`deskpetw` launches without a console window on Windows). |
| `deskpet list` | List all discovered pet packs under `pets/`. |
| `deskpet validate` | Validate all `pet.json` manifests and `1536x2288` spritesheet dimensions. |
| `deskpet hook` | Read an Antigravity hook JSON payload from `stdin`, persist `state.json`, notify the bridge, and exit `0`. |
| `deskpet install-plugin [--target DIR] [--plugin-src DIR] [--pets-dir DIR] [--without-sidecar]` | Install the Antigravity hooks plugin and optional sidecar. |
| `deskpet uninstall-plugin [--target DIR] [--purge-state]` | Safely remove the Antigravity plugin (and optionally `~/.deskpet/state.json`). |
| `deskpet convert INPUT [-o OUT_DIR] [--bg {auto,black,white,none}] [--tolerance N] [--no-upscale] [--webp-method {0..6}]` | Convert an `8x11` spritesheet into a `1536x2288` atlas and 9 animated WebP files (requires `deskpet[tools]`). |

<details>
<summary>Local Development &amp; Verification Scripts</summary>

Clone the repository, install dev dependencies, and run the wrappers without activating `.venv`:

```powershell
uv sync --locked --extra dev
.\scripts\deskpet.ps1
.\scripts\verify.ps1
```

On POSIX shells, use `./scripts/deskpet.sh` and `./scripts/verify.sh` (`--fix` applies `ruff` fixes and formatting).

</details>

## Documentation & Policies

- [Architecture Overview](https://github.com/LuiccianDev/deskpet/blob/master/docs/architecture.md)
- [Antigravity Integration](https://github.com/LuiccianDev/deskpet/blob/master/docs/antigravity-integration.md)
- [Creating Pets &amp; Spritesheet Converter](https://github.com/LuiccianDev/deskpet/blob/master/docs/creating-pets.md)
- [AI Spritesheet Prompts](https://github.com/LuiccianDev/deskpet/blob/master/docs/spritesheet-prompts.md)
- [Agent Guidelines](https://github.com/LuiccianDev/deskpet/blob/master/AGENTS.md)
- [Contributing](https://github.com/LuiccianDev/deskpet/blob/master/CONTRIBUTING.md)
- [Changelog](https://github.com/LuiccianDev/deskpet/blob/master/CHANGELOG.md)
- [Security Policy](https://github.com/LuiccianDev/deskpet/blob/master/SECURITY.md)

## License

Code is released under the MIT License (see [LICENSE](https://github.com/LuiccianDev/deskpet/blob/master/LICENSE)). Shipped sprite packs in `pets/` and project artwork in `assets/` are AI-generated and assembled for `deskpet` by **LuiccianDev** (inspired by classic anime character archetypes) and may be freely reused with attribution under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
