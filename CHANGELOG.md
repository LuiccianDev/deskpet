# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
