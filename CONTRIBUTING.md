# Contributing to Deskpet

Thank you for contributing to `deskpet`. Please read the guidelines below before opening a pull request.

## Development Setup

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```powershell
git clone https://github.com/LuiccianDev/deskpet.git
cd deskpet
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
```

Run the full verification suite before committing:

```powershell
.\scripts\verify.ps1
```

On Linux or macOS, run `./scripts/verify.sh` (`--fix` / `-Fix` applies `ruff` lint and formatting fixes).

## Architectural Boundaries

1. **Minimal runtime dependencies:** `[project.dependencies]` in `pyproject.toml` must contain only `PySide6-Essentials>=6.8.0`. Keep `Pillow` and `numpy` isolated under `[project.optional-dependencies] tools` and import them lazily.
2. **Single source of truth:** `PetState` and `ANIMATIONS` live exclusively in `src/deskpet/models.py`. Do not duplicate row indices or frame timings in `ui.py`, `spritesheet.py`, or `hooks.py`.
3. **Qt-free core modules:** Never import `PySide6` inside `models.py`, `registry.py`, `behavior.py`, `hooks.py`, `bridge.py`, or `spritesheet.py`.
4. **Loopback and hook safety:** `BridgeServer` binds strictly to `127.0.0.1` (`allow_reuse_address = False`), and `deskpet hook` must always exit `0` within 200 ms.

## Adding a New Pet Pack

New characters belong under `pets/<id>/` with:

- `pet.json` (`spriteVersionNumber: 2`, valid `id`, `displayName`, `description`, `spritesheetPath`)
- `spritesheet.webp` (`1536x2288` RGBA WebP, `8` columns by `11` rows)

Use `deskpet convert` to process raw `8x11` sheets and verify all packs with `.\scripts\deskpet.ps1 validate`. See [Creating Pets](docs/creating-pets.md) and [AI Spritesheet Prompts](docs/spritesheet-prompts.md) for layout details.

## Pull Requests

1. Create a feature branch from `master`.
2. Add or update unit tests in `tests/` for any behavioral change.
3. Confirm `.\scripts\verify.ps1` (or `./scripts/verify.sh`) passes cleanly.
4. Keep documentation in `README.md` and `docs/` synchronized with CLI flags or config changes.
