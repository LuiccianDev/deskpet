#!/usr/bin/env pwsh
<#
.SYNOPSIS
    Launch Deskpet or any Deskpet CLI subcommand without activating .venv.
.EXAMPLE
    .\scripts\deskpet.ps1
    .\scripts\deskpet.ps1 --pet kitsune
    .\scripts\deskpet.ps1 validate
#>
[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$DeskpetArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvExe = Join-Path $RepoRoot ".venv\Scripts\deskpet.exe"

if (Test-Path $VenvExe) {
    & $VenvExe @DeskpetArgs
    exit $LASTEXITCODE
}

if (Get-Command "uv" -ErrorAction SilentlyContinue) {
    & uv run --no-sync --project $RepoRoot deskpet @DeskpetArgs
    exit $LASTEXITCODE
}

throw "Could not find .venv\Scripts\deskpet.exe or uv in PATH."
