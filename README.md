<div align="center">

<img src="https://raw.githubusercontent.com/LuiccianDev/deskpet/main/assets/Deskpet_gif.gif" alt="Deskpet animated preview" width="200" />


<p><em>Lightweight PySide6 desktop pet companion with data-driven sprite packs, Antigravity lifecycle hooks, and spritesheet tooling.</em></p>

</div>



[![CI](https://github.com/LuiccianDev/deskpet/actions/workflows/ci.yml/badge.svg)](https://github.com/LuiccianDev/deskpet/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/LuiccianDev/deskpet)](https://github.com/LuiccianDev/deskpet/releases)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/LuiccianDev/deskpet/blob/main/LICENSE)
</div>
`deskpet` renders animated desktop companions using native `QPainter` on `PySide6-Essentials` (no Electron or WebView2 runtime), discovers character packs from `pets/`, and optionally syncs animations with Antigravity agent lifecycle hooks.

## Quickstart

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```powershell
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e .
.\scripts\deskpet.ps1
```

On Linux or macOS, use `./scripts/deskpet.sh` instead of `.\scripts\deskpet.ps1`.

Launch a specific character, disable autonomous moods, or run completely offline without the local HTTP bridge:

```powershell
.\scripts\deskpet.ps1 --pet kitsune
.\scripts\deskpet.ps1 --pet amber --no-auto
.\scripts\deskpet.ps1 --no-bridge
```

## Capabilities

- **Low memory footprint:** Native `QPainter` rendering on `PySide6-Essentials` keeps runtime dependencies minimal.
- **Data-driven pet packs:** Discovers every `pets/<id>/pet.json` (`spriteVersionNumber: 2`) with boundary containment and `1536x2288` atlas validation.
- **Interactive behavior:** Autonomous walking and mood changes, click reactions, double-click focus mode, fast-drag startle response, and right-click pet switching.
- **Decoupled Antigravity integration:** Connects lifecycle hooks (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `PostInvocation`, `Stop`) over `127.0.0.1` and `~/.deskpet/state.json`, with an optional `aux_pane` sidecar panel. Each layer operates independently.
- **Spritesheet CLI:** `deskpet convert` slices `8x11` sheets, removes outer backgrounds via perimeter flood-fill, and exports `1536x2288` RGBA WebP atlases plus animated previews.

## Included Pets

| ID | Display Name | Description |
| :--- | :--- | :--- |
| `amber` | Amber | An orange-haired schoolgirl companion. |
| `aqua-maid` | Aqua Maid | A blue-haired chibi maid companion. |
| `ryu-chan` | Ryu-chan | A silver-haired dragon girl companion. |
| `kitsune` | Kitsune | A cheerful fox-girl companion. |

## Antigravity Integration

Install the decoupled Antigravity plugin into `~/.gemini/config/plugins/deskpet/`:

```powershell
# Hooks + optional sidecar panel
.\scripts\deskpet.ps1 install-plugin

# Hooks only (no sidecar panel)
.\scripts\deskpet.ps1 install-plugin --without-sidecar
```

See the [Antigravity Integration Guide](https://github.com/LuiccianDev/deskpet/blob/main/docs/antigravity-integration.md) for independent operating modes, port configuration (`--hook-port` / `DESKPET_PORT`), and troubleshooting.

## CLI Reference

| Command | Description |
| :--- | :--- |
| `deskpet [--pets-dir DIR] [--pet ID] [--no-auto] [--hook-port PORT] [--no-bridge]` | Launch the floating desktop pet window. |
| `deskpet list` | List all discovered pet packs under `pets/`. |
| `deskpet validate` | Validate all `pet.json` manifests and `1536x2288` spritesheet dimensions. |
| `deskpet hook` | Read an Antigravity hook JSON payload from `stdin`, persist `state.json`, notify the bridge, and exit `0`. |
| `deskpet install-plugin [--target DIR] [--without-sidecar]` | Install the Antigravity hooks plugin and optional sidecar. |
| `deskpet convert INPUT [-o OUT_DIR] [--bg {auto,black,white,none}] [--tolerance N] [--no-upscale]` | Convert an `8x11` spritesheet into a `1536x2288` atlas and 9 animated WebP files (requires `deskpet[tools]`). |

<details>
<summary>Development &amp; Verification Scripts</summary>

Install dev and spritesheet tools, then run the unified verification script:

```powershell
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
.\scripts\verify.ps1
```

On POSIX shells, run `./scripts/verify.sh` (`--fix` applies `ruff` fixes and formatting).

</details>

## Documentation & Policies

- [Architecture Overview](https://github.com/LuiccianDev/deskpet/blob/main/docs/architecture.md)
- [Antigravity Integration](https://github.com/LuiccianDev/deskpet/blob/main/docs/antigravity-integration.md)
- [Creating Pets &amp; Spritesheet Converter](https://github.com/LuiccianDev/deskpet/blob/main/docs/creating-pets.md)
- [AI Spritesheet Prompts](https://github.com/LuiccianDev/deskpet/blob/main/docs/spritesheet-prompts.md)
- [Agent Guidelines](https://github.com/LuiccianDev/deskpet/blob/main/AGENTS.md)
- [Changelog](https://github.com/LuiccianDev/deskpet/blob/main/CHANGELOG.md)
- [Security Policy](https://github.com/LuiccianDev/deskpet/blob/main/SECURITY.md)

## License

MIT License (see [LICENSE](https://github.com/LuiccianDev/deskpet/blob/main/LICENSE)).
