# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.4] - 2026-12-13

### Added

- Animation `variants` (`v2`/`v3` strips and hook/click trigger routing) plus Flow v2 chroma-green spritesheet assembly (`assemble_v2_pack()`, `despill_green()`).
- Shipped pet pack `femme_soule` (`pets/femme_soule/`, `1536x2288` RGBA `spritesheet.webp`).
- Plugin logo (`plugin/assets/logo.webp`) declared through the `logo` field in `plugin/plugin.json`.

### Fixed

- Sidecar no longer flashes default colors on first paint; `GET /` serves `index.html` with the active Antigravity theme already applied.
- Sidecar WebGL Aurora shader no longer flickers on horizontal panel resize (`drawCurrent()` synchronous redraw on resize, `u_aspect` centering, and micro-dithering).
- `deskpet install-plugin` now copies the plugin `assets/` directory so the logo is installed.

## [0.1.3] - 2026-12-08

### Added

- Safe `deskpet uninstall-plugin [--target DIR] [--purge-state]` CLI command and Qt-free `deskpet.uninstall` module (`UninstallReport`, `uninstall_plugin()`) with manifest ownership checks, symlink containment, `hooks.json`-first removal, Windows lock retries, and clean exit codes (`0` / `1` / `2`).

### Fixed

- Resolve `deskpet.__version__` dynamically from `pyproject.toml` / package metadata (`test_package_version_matches_manifests`).
- Unify `:root` `--glow-alpha: 0.78` and compute contrast-aware `--accent-ink` (`#ffffff` / `#0e1116`) for `button.primary` on light IDE themes in `plugin/sidecars/deskpet/index.html`.
- Increase `plugin/hooks.json` command timeout from `5s` to `10s` to prevent cold-start Python timeouts on Windows.

## [0.1.2] - 2026-12-08

### Added

- Qt-free `deskpet.theme` module (`load_ide_theme()`, `bubble_colors()`, `build_menu_stylesheet()`) reading Antigravity's active Appearance theme (`app_storage.json` / `DESKPET_THEME_FILE`) with `(mtime_ns, st_size)` caching, exposed under `theme` in sidecar `GET /api/status` and applied to `PetWindow` bubbles and `QMenu`.
- Undock / Dock flow between the Antigravity sidecar and floating desktop window: `BridgeCallbacks.on_quit` + `POST /shutdown` in `bridge.py`/`ui.py` and `POST /api/recall` + **Release to Desktop** / **Recall to Panel** toggle in the sidecar.
- Compact 2-tab sidecar UI (`Control` and `Stage`) synchronized with Antigravity `--ide-bg`, `--ide-fg`, and `--ide-accent` tokens, featuring a multi-plume WebGL1 **Aurora** shader (`Aurora`, `Glow`, `Solid` backdrop modes) and `Character` (live spritesheet sampling), `IDE Theme`, and `Custom` palettes.
- `[project.gui-scripts]` entrypoint `deskpetw = "deskpet.cli:gui_main"` for console-free Windows launches.

### Fixed

- Prefer sibling `pythonw.exe` with `CREATE_NO_WINDOW` only (removing `DETACHED_PROCESS` to avoid opening empty Windows Terminal tabs) and guard sidecar `/api/launch` with `probe_bridge` inside `launch_lock` plus a monotonic 3.0s cooldown.
- Read `ANTIGRAVITY_SIDECAR_WEB_PORT` in `plugin/sidecars/deskpet/server.py` and increase `hooks.json` command timeout to `5s`.
- Parse IPv6 loopback `Host` headers (`[::1]:<port>`) via `urllib.parse.urlsplit` in `BridgeHandler`.
- Update sidecar files in place with `shutil.copytree(..., dirs_exist_ok=True)` in `deskpet install-plugin` to avoid Windows `WinError 32` while the sidecar is running, and normalize `pythonw.exe` to `python.exe` in generated hook/sidecar configs.
- Guard `gui_main()` against `None` standard streams under `pythonw.exe` and filter invalid pet packs via `validate_pack(..., check_dimensions=False)` before `run_app()`.

## [0.1.1] - 2026-12-08

### Added

- Bundled `pets/` and `plugin/` inside built wheels under `deskpet/_bundled/` via `[tool.hatch.build.targets.wheel.force-include]`, with `_bundled` resolution fallbacks in `default_pets_dir()` and `_default_plugin_src_dir()` for `uvx deskpet`, `uv tool install`, and `pip install`.
- Automated PyPI Trusted Publishing (OIDC) job in `.github/workflows/release.yml` using `pypa/gh-action-pypi-publish@release/v1` with `environment: pypi` and `id-token: write`.

### Fixed

- Use the active window screen `(self.screen() or QApplication.primaryScreen())` in `PetWindow._step_walk()` so pets walk properly across secondary monitors.
- Emit a clear `sys.stderr` warning in `PetWindow.select_pet()` when `QPixmap` fails to load a spritesheet (`isNull()`).
- Combine `CREATE_NO_WINDOW` with `DETACHED_PROCESS` on Windows in the sidecar `/api/launch` endpoint to prevent console window flashes.

## [0.1.0] - 2026-12-07

### Added

- Modular `src/deskpet/` package built on `PySide6-Essentials` with a Qt-free behavior and hook core (`models`, `registry`, `behavior`, `hooks`, `bridge`, `spritesheet`, `ui`, `cli`).
- Four validated data-driven `v2` sprite packs under `pets/` (`amber`, `aqua-maid`, `kitsune`, `ryu-chan`).
- `deskpet convert` CLI for `8x11` spritesheet slicing, perimeter flood-fill background removal, and `1536x2288` RGBA WebP export.
- Decoupled Antigravity integration (`deskpet hook`, `BridgeServer` on `127.0.0.1`, `plugin/` hooks + optional sidecar panel, and `deskpet install-plugin`).
- Cross-platform launcher and verification scripts (`scripts/deskpet.ps1`, `scripts/deskpet.sh`, `scripts/verify.ps1`, `scripts/verify.sh`).
- Project documentation (`README.md`, `SECURITY.md`, `docs/*.md`), GitHub Actions CI/Release workflows, and issue/PR templates.
