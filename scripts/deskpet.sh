#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ -x "$REPO_ROOT/.venv/bin/deskpet" ]]; then
  exec "$REPO_ROOT/.venv/bin/deskpet" "$@"
elif [[ -x "$REPO_ROOT/.venv/Scripts/deskpet.exe" ]]; then
  exec "$REPO_ROOT/.venv/Scripts/deskpet.exe" "$@"
elif command -v uv >/dev/null 2>&1; then
  exec uv run --no-sync --project "$REPO_ROOT" deskpet "$@"
else
  echo "Error: could not find .venv deskpet binary or uv in PATH." >&2
  exit 1
fi
