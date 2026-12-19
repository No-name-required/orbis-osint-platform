# Starts the isolated visitor-facing tracking service on 127.0.0.1:8008.
# This is the only service that start_cloudflare_tunnel.ps1 will expose.
[CmdletBinding()]
param(
    [string]$ApiDir = "",
    [int]$Port = 0
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "orbis-common.ps1")

$paths = Get-OrbisPaths -RepoRoot $PSScriptRoot
if ($ApiDir) { $paths.ApiDir = (Resolve-Path -LiteralPath $ApiDir).Path }
$port = if ($Port -gt 0) { $Port } elseif ($env:ORBIS_TRACKING_PORT) { [int]$env:ORBIS_TRACKING_PORT } else { 8008 }
$healthUrl = "http://127.0.0.1:$port/healthz"
$pidFile = Join-Path $paths.RuntimeDir "tracking.pid"

if (-not (Test-Path -LiteralPath $paths.VenvPython)) {
    Write-Host "Python venv not found: $($paths.VenvPython)" -ForegroundColor Red
    Write-Host "Create it with: python -m venv `"$($paths.ApiDir)\.venv`" and install `"$($paths.ApiDir)\requirements.txt`"."
    exit 1
}
if (-not (Test-Path -LiteralPath $paths.TrackingScript)) {
    Write-Host "Tracking service script not found: $($paths.TrackingScript)" -ForegroundColor Red
    exit 1
}

$existing = Get-OrbisPortListener -Port $port
if ($null -ne $existing) {
    if (Test-OrbisTrackingHealth -TrackingUrl "http://127.0.0.1:$port") {
        if (-not (Test-Path -LiteralPath $pidFile)) {
            Set-Content -LiteralPath $pidFile -Value ([string]$existing.OwningProcess) -Encoding ASCII
        }
        Write-Host "Tracking service is already running on 127.0.0.1:$port (PID $($existing.OwningProcess))."
        exit 0
    }
    Write-Host "Port $port is already in use by PID $($existing.OwningProcess), which is not the ORBIS tracking service." -ForegroundColor Red
    exit 1
}

$outLog = Join-Path $paths.RuntimeDir "tracking.out.log"
$errLog = Join-Path $paths.RuntimeDir "tracking.err.log"
try { Set-Content -LiteralPath $outLog -Value "" -Encoding UTF8 -ErrorAction SilentlyContinue } catch { }
try { Set-Content -LiteralPath $errLog -Value "" -Encoding UTF8 -ErrorAction SilentlyContinue } catch { }

$env:ORBIS_RUNTIME_DIR = $paths.RuntimeDir
$env:ORBIS_REPO_DIR = $paths.RepoRoot
$env:ORBIS_TRACKING_HOST = "127.0.0.1"
$env:ORBIS_TRACKING_PORT = [string]$port

$proc = Start-Process -FilePath $paths.VenvPython -ArgumentList @("-u", "`"$($paths.TrackingScript)`"") -WorkingDirectory $paths.ApiDir -RedirectStandardOutput $outLog -RedirectStandardError $errLog -WindowStyle Hidden -PassThru
Set-Content -LiteralPath $pidFile -Value ([string]$proc.Id) -Encoding ASCII

$healthy = $false
$deadline = (Get-Date).AddSeconds(20)
while ((Get-Date) -lt $deadline) {
    if ($proc.HasExited) { break }
    if (Test-OrbisTrackingHealth -TrackingUrl "http://127.0.0.1:$port" -TimeoutSec 2) { $healthy = $true; break }
    Start-Sleep -Milliseconds 300
}

if (-not $healthy) {
    $tail = Get-OrbisLogTail -Path $errLog -Lines 20
    Write-Host "Tracking service failed to become healthy on 127.0.0.1:$port." -ForegroundColor Red
    if ($tail) { Write-Host $tail -ForegroundColor DarkYellow }
    Stop-OrbisProcess -ProcessId $proc.Id -ExpectedName "python" | Out-Null
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
    exit 1
}

if (-not (Test-OrbisLoopbackPort -Port $port)) {
    Write-Host "Security check failed: tracking service is not listening only on loopback port $port." -ForegroundColor Red
    Stop-OrbisProcess -ProcessId $proc.Id -ExpectedName "python" | Out-Null
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
    exit 1
}

Write-Host "Tracking service started: http://127.0.0.1:$port (PID $($proc.Id), loopback only)."
Write-Host "Logs: $outLog and $errLog"
exit 0
