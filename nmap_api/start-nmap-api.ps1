$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$python = "C:\Python315\python.exe"
if (-not (Test-Path $python)) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) { throw "Python was not found. Install Python 3.10+ or run server.py with an interpreter." }
    $python = $cmd.Source
}

Set-Location $root
Write-Host "Starting ORBIS Nmap API on http://127.0.0.1:8004"
& $python "nmap_api\server.py" --host 127.0.0.1 --port 8004
