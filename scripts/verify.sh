#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

FIX=0
if [[ "${1:-}" == "--fix" ]]; then
  FIX=1
fi

run_tool() {
  local name="$1"
  shift
  if [[ -x ".venv/bin/$name" ]]; then
    ".venv/bin/$name" "$@"
  elif [[ -x ".venv/Scripts/$name.exe" ]]; then
    ".venv/Scripts/$name.exe" "$@"
  elif command -v uv >/dev/null 2>&1; then
    uv run --no-sync "$name" "$@"
  else
    echo "Error: required tool '$name' not found in .venv or via uv." >&2
    exit 1
  fi
}

if [[ "$FIX" -eq 1 ]]; then
  echo "==> Ruff lint (fix)"
  run_tool ruff check --fix src tests plugin
  echo "==> Ruff format (apply)"
  run_tool ruff format src tests plugin
fi

echo "==> Ruff lint check"
run_tool ruff check src tests plugin

echo "==> Ruff format check"
run_tool ruff format --check src tests plugin

echo "==> Pytest suite"
run_tool pytest -v --cov=src/deskpet --cov=plugin --cov-report=term-missing --cov-fail-under=85

echo "==> Validate shipped pet packs"
run_tool deskpet validate

echo "All verification checks passed."
