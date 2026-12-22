param([switch]$Install, [int]$Port=8000)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
$python = 'python'
if (Test-Path '.venv\Scripts\python.exe') { $python = '.\.venv\Scripts\python.exe' }
if ($Install) {
    & $python -m pip install -r web/requirements.txt
    if ($LASTEXITCODE -ne 0) { throw 'Dependency install failed' }
}
if (-not (Test-Path 'data\web.sqlite3')) {
    $secret = Read-Host 'Set a local admin password (at least 12 characters)' -AsSecureString
    $env:ADMIN_PASSWORD = [pscredential]::new('admin',$secret).GetNetworkCredential().Password
    if ($env:ADMIN_PASSWORD.Length -lt 12) { throw 'Password too short' }
}
$env:COOKIE_SECURE = '0'
$env:GRADING_MODE = 'demo'
$env:ALLOW_REGISTER = '0'
$env:WEB_DB = (Join-Path (Get-Location) 'data\web.sqlite3')
try {
    Write-Host "Open http://127.0.0.1:$Port in your browser."
    & $python -m uvicorn web.app:app --host 127.0.0.1 --port $Port --workers 1 --no-access-log
} finally {
    Remove-Item Env:ADMIN_PASSWORD -ErrorAction SilentlyContinue
}
