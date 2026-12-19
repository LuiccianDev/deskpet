# AGENTS.md

Repository guidance for AI coding agents working in `deskpet`.

## Project Overview

`deskpet` is a lightweight Python desktop pet application built on `PySide6-Essentials` with data-driven sprite packs (`pets/`), an optional `127.0.0.1` HTTP hook bridge, an Antigravity lifecycle hooks + sidecar plugin (`plugin/`), and a spritesheet conversion CLI (`deskpet convert`).

## Hard Constraints

1. **Keep runtime dependencies minimal:** `[project.dependencies]` in `pyproject.toml` must contain only `PySide6-Essentials>=6.8.0`. Never add full `PySide6`, `pyside6-webengine`, Electron, or heavy runtime frameworks. Keep `Pillow` and `numpy` optional under `[project.optional-dependencies] tools` and import them lazily.
2. **Single source of truth for animations:** `PetState` and `ANIMATIONS` live exclusively in `src/deskpet/models.py`. Do not duplicate row indices or frame timings in `ui.py`, `spritesheet.py`, or `hooks.py`.
3. **Keep `behavior.py`, `hooks.py`, and `fs_safety.py` Qt-free:** Headless unit tests in CI run without a display server. Never import `PySide6` inside `models.py`, `registry.py`, `behavior.py`, `hooks.py`, `bridge.py`, `theme.py`, `uninstall.py`, `fs_safety.py`, or `spritesheet.py`.
4. **Decoupled Antigravity integration:** Each layer (`deskpet` standalone, `hooks.json`, `plugin/sidecars/deskpet`) must operate independently. `deskpet hook` must always exit `0` within 200 ms even when the bridge is closed. `BridgeServer` must bind strictly to `127.0.0.1` with `allow_reuse_address = False`.
5. **Data-driven pet packs & bundled wheel assets:** New characters belong in `pets/<id>/` with `pet.json` (`spriteVersionNumber: 2`) and a `1536x2288` RGBA `spritesheet.webp`. `pyproject.toml` bundles `pets/` and `plugin/` into wheels under `deskpet/_bundled/`; `default_pets_dir()` (`registry.py`) and `_default_plugin_src_dir()` (`cli.py`) resolve `_bundled/` before editable checkout fallbacks without implicit `Path.cwd()` lookups. Do not hardcode character lists in Python.
6. **Safe I/O and loopback security:** Route state, theme, token, manifest, pack asset, plugin staging, and export file I/O through `deskpet.fs_safety` (atomic writes, bounded reads, symlink/junction rejection). Keep bridge and sidecar requests on `127.0.0.1` with strict `Host`/`Origin`/`Sec-Fetch-Site` checks, per-session bearer tokens on mutating endpoints, CSP/security headers, and bounded request bodies.
7. **Release version parity:** Before releasing, move `CHANGELOG.md` from `[Unreleased]` to the release version and keep `pyproject.toml`, `plugin/plugin.json`, `uv.lock`, and the git tag `vX.Y.Z` aligned.

## Directory Map

| Path | Purpose |
| :--- | :--- |
| `src/deskpet/` | Core package (`models`, `registry`, `behavior`, `hooks`, `bridge`, `theme`, `uninstall`, `fs_safety`, `spritesheet`, `ui`, `cli`). |
| `pets/` | Shipped character packs (`amber`, `aqua-maid`, `femme_soule`, `kitsune`, `ryu-chan`). |
| `plugin/` | Antigravity plugin template (`plugin.json`, `hooks.json`, `scripts/run_hook.py`, optional `sidecars/deskpet/`). |
| `tests/` | Unit, bridge, sidecar, CLI, and shipped-pack validation tests. |
| `scripts/` | Cross-platform wrapper and verification scripts (`deskpet.ps1`, `deskpet.sh`, `verify.ps1`, `verify.sh`). |
| `docs/` | Architecture, integration, pet creation, and spritesheet prompt documentation. |

## Windows & Docs Operational Notes

- **Hook UTF-8 & HTTP safety:** `hooks.py` and `plugin/scripts/run_hook.py` must decode `sys.stdin.buffer` as UTF-8 (`errors="replace"`), retry `os.replace()` briefly on `PermissionError`, and drain bounded bodies on early HTTP errors in `BridgeServer` to avoid `WinError 10054`.
- **`uv` `pythonw.exe` shim:** On Windows, `.venv\Scripts\pythonw.exe` is a launcher shim that exits immediately after spawning the base Python process; do not monitor the shim PID for liveness.
- **Windows console & multi-monitor UI:** Sidecar `/api/launch` on `os.name == "nt"` must prefer sibling `pythonw.exe` and pass `CREATE_NO_WINDOW` (without `DETACHED_PROCESS` to avoid opening empty Windows Terminal tabs). `PetWindow._step_walk()` must use `(self.screen() or QApplication.primaryScreen()).availableGeometry()` with a `None` guard.
- **Default branch & authorship:** The default branch on `LuiccianDev/deskpet` is `master` (never `main`). Apply Dependabot updates directly on `master` under the owner's authorship and close the bot PR rather than merging bot commits.
- **Sidecar UI baseline:** Keep the 2-tab (`Control` / `Stage`) Antigravity-themed layout and bottom-edge multi-plume `Aurora` WebGL1 shader (`Character` palette default); avoid geometric/striped shaders (`dunes`) across the sprite.
- **Root `README.md` links:** Because `pyproject.toml` is at the repository root, `docs-craft` (`check_docs.py`) flags relative links in `README.md` (`REGISTRY_RELATIVE_LINK`); use absolute HTTPS URLs there.

## Verification Commands

Run all checks before committing (`.\scripts\verify.ps1` on Windows or `./scripts/verify.sh` on POSIX):

```powershell
.\scripts\verify.ps1
```
