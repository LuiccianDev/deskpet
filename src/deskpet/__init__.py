"""Deskpet desktop companion package."""

from __future__ import annotations

import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

__all__ = ["__version__"]


def _resolve_version() -> str:
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            ver = data.get("project", {}).get("version")
            if isinstance(ver, str) and ver.strip():
                return ver.strip()
        except (OSError, tomllib.TOMLDecodeError):
            pass
    try:
        return version("deskpet")
    except PackageNotFoundError:
        return "0.0.0"


__version__ = _resolve_version()
