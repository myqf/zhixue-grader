# One-time setup: create a local venv and install dependencies.
# Usage: powershell -ExecutionPolicy Bypass -File .\setup.ps1
# NOTE: kept ASCII-only on purpose - Windows PowerShell 5.1 misparses UTF-8 without BOM.

param([switch]$WithDeepSeek)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here

# 1) Find a usable Python (3.10+)
$base = $null
$localPy = Join-Path $here '.venv\Scripts\python.exe'

if (Test-Path $localPy) {
    $base = $localPy
} else {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $base = $cmd.Source }
}
if (-not $base) { throw 'Python 3.10+ not found. Install Python and add it to PATH.' }
Write-Host "Using Python: $base"

# 2) Create venv
$venvPy = Join-Path $here '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPy)) {
    Write-Host 'Creating virtual environment .venv ...'
    & $base -m venv (Join-Path $here '.venv')
}

# 3) Install dependencies
Write-Host 'Installing playwright / pymupdf / pypdf ...'
& $venvPy -m pip install --quiet --upgrade pip
& $venvPy -m pip install --quiet playwright pymupdf pypdf

if ($WithDeepSeek) {
    Write-Host 'Installing DeepSeek Harness Python SDK and its runtime ...'
    & $venvPy -m pip install deepseek-harness-sdk==0.2.2rc2
    if ($LASTEXITCODE -ne 0) { throw 'DeepSeek Harness SDK installation failed.' }
}

# 4) Browser engine (only the "login" command needs it)
Write-Host 'Installing Chromium for playwright (skipped if present) ...'
& $venvPy -m playwright install chromium

# 5) Self check
Write-Host ''
Write-Host 'Self check:'
& $venvPy -c "import playwright, fitz, pypdf; print('  deps OK')"
Write-Host ''
Write-Host 'Done. Next steps:'
Write-Host '  .\zx.cmd login     # log in to zhixue.com and remember the paper'
Write-Host '  .\zx.cmd status    # show progress'
Write-Host '  .\zx.cmd grade     # dry run (no scores written)'
