#!/usr/bin/env pwsh
<#
.SYNOPSIS
    Run all Deskpet verification checks (lint, formatting, tests, and pack validation).
.PARAMETER Fix
    Automatically apply ruff lint fixes and formatting before running checks.
#>
[CmdletBinding()]
param(
    [switch]$Fix
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

function Invoke-RepoTool {
    param(
        [string]$Label,
        [string]$Tool,
        [string[]]$Arguments
    )
    Write-Host "==> $Label" -ForegroundColor Cyan
    $VenvExe = Join-Path $RepoRoot ".venv\Scripts\$Tool.exe"
    if (Test-Path $VenvExe) {
        & $VenvExe @Arguments
    }
    elseif (Get-Command "uv" -ErrorAction SilentlyContinue) {
        & uv run --no-sync $Tool @Arguments
    }
    else {
        throw "Required tool '$Tool' was not found in .venv\Scripts or via uv."
    }

    if ($LASTEXITCODE -ne 0) {
        throw "Step failed ($LASTEXITCODE): $Label"
    }
}

try {
    if ($Fix) {
        Invoke-RepoTool "Ruff lint (fix)" "ruff" @("check", "--fix", "src", "tests", "plugin")
        Invoke-RepoTool "Ruff format (apply)" "ruff" @("format", "src", "tests", "plugin")
    }

    Invoke-RepoTool "Ruff lint check" "ruff" @("check", "src", "tests", "plugin")
    Invoke-RepoTool "Ruff format check" "ruff" @("format", "--check", "src", "tests", "plugin")
    Invoke-RepoTool "Pytest suite" "pytest" @("-v", "--cov=src/deskpet", "--cov=plugin", "--cov-report=term-missing", "--cov-fail-under=85")
    Invoke-RepoTool "Validate shipped pet packs" "deskpet" @("validate")

    Write-Host "All verification checks passed." -ForegroundColor Green
}
finally {
    Pop-Location
}
