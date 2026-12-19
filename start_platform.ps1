# Starts the local ORBIS platform: UI on 127.0.0.1:8765, private admin API on
# 127.0.0.1:8007 and (by default) the isolated tracking service on 127.0.0.1:8008.
# Use start_cloudflare_tunnel.ps1 (or -WithTunnel) to expose ONLY port 8008.
[CmdletBinding()]
param(
    [switch]$SkipTrackingService,
    [switch]$WithTunnel,
    [ValidateSet("quick", "named")][string]$TunnelMode = "quick",
    [string]$PublicBaseUrl = ""
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "orbis-common.ps1")

$paths = Get-OrbisPaths -RepoRoot $PSScriptRoot
if (-not (Test-Path -LiteralPath $paths.VenvPython)) {
    Write-Host "Python venv not found: $($paths.VenvPython)" -ForegroundColor Red
    Write-Host "Create it with: python -m venv `"$($paths.ApiDir)\.venv`" and install `"$($paths.ApiDir)\requirements.txt`"."
    exit 1
}
if (-not (Test-Path -LiteralPath $paths.AdminScript)) {
    Write-Host "Admin API script not found: $($paths.AdminScript)" -ForegroundColor Red
    exit 1
}

$uiPythonCmd = Get-Command python.exe -ErrorAction SilentlyContinue
$uiPython = if ($uiPythonCmd) { $uiPythonCmd.Source } else { $paths.VenvPython }

function Wait-HttpOk {
    param([string]$Url, [int]$Seconds, [string]$ExpectedService = "")
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $resp = Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec 2 -ErrorAction Stop
            if ([int]$resp.StatusCode -eq 200) {
                if (-not $ExpectedService) { return $true }
                $data = $resp.Content | ConvertFrom-Json
                if ($data.status -eq "ok" -and $data.service -eq $ExpectedService) { return $true }
            }
        } catch { }
        Start-Sleep -Milliseconds 350
    }
    return $false
}

# ------------------------------------------------------------------ UI ----
$uiPidFile = Join-Path $paths.RuntimeDir "ui.pid"
$uiPort = 8765
$uiListener = Get-OrbisPortListener -Port $uiPort
if ($null -ne $uiListener) {
    Write-Host "ORBIS UI already listening on http://127.0.0.1:$uiPort (PID $($uiListener.OwningProcess))."
} else {
    if (-not (Test-Path -LiteralPath $uiPython)) {
        Write-Host "No Python executable found to serve the UI." -ForegroundColor Red
        exit 1
    }
    $uiOut = Join-Path $paths.RuntimeDir "ui.out.log"
    $uiErr = Join-Path $paths.RuntimeDir "ui.err.log"
    try { Set-Content -LiteralPath $uiOut -Value "" -Encoding UTF8 -ErrorAction SilentlyContinue } catch { }
    try { Set-Content -LiteralPath $uiErr -Value "" -Encoding UTF8 -ErrorAction SilentlyContinue } catch { }
    $uiProc = Start-Process -FilePath $uiPython -ArgumentList @("-u", "-m", "http.server", "$uiPort", "--bind", "127.0.0.1") -WorkingDirectory $paths.RepoRoot -RedirectStandardOutput $uiOut -RedirectStandardError $uiErr -WindowStyle Hidden -PassThru
    Set-Content -LiteralPath $uiPidFile -Value ([string]$uiProc.Id) -Encoding ASCII
    if (-not (Wait-HttpOk -Url "http://127.0.0.1:$uiPort/" -Seconds 15)) {
        Write-Host "ORBIS UI failed to start on http://127.0.0.1:$uiPort." -ForegroundColor Red
        Write-Host (Get-OrbisLogTail -Path $uiErr -Lines 15) -ForegroundColor DarkYellow
        Stop-OrbisProcess -ProcessId $uiProc.Id -ExpectedName "python" | Out-Null
        Remove-Item -LiteralPath $uiPidFile -Force -ErrorAction SilentlyContinue
        exit 1
    }
    Write-Host "ORBIS UI started: http://127.0.0.1:$uiPort (PID $($uiProc.Id), loopback only)."
}

# -------------------------------------------------------- Private Admin API ----
$adminPidFile = Join-Path $paths.RuntimeDir "admin-api.pid"
$adminPort = 8007
$adminHealthUrl = "http://127.0.0.1:$adminPort/api/health"
$adminListener = Get-OrbisPortListener -Port $adminPort
if ($null -ne $adminListener) {
    $existingAdmin = Get-OrbisJson -Url $adminHealthUrl -TimeoutSec 3
    if ($null -ne $existingAdmin -and $existingAdmin.service -eq "orbis-link-admin" -and $existingAdmin.status -eq "ok") {
        Write-Host "Admin API already listening on http://127.0.0.1:$adminPort (PID $($adminListener.OwningProcess))."
    } else {
        Write-Host "Port $adminPort is already in use by PID $($adminListener.OwningProcess), which is not the ORBIS admin API." -ForegroundColor Red
        exit 1
    }
} else {
    $adminOut = Join-Path $paths.RuntimeDir "admin-api.out.log"
    $adminErr = Join-Path $paths.RuntimeDir "admin-api.err.log"
    try { Set-Content -LiteralPath $adminOut -Value "" -Encoding UTF8 -ErrorAction SilentlyContinue } catch { }
    try { Set-Content -LiteralPath $adminErr -Value "" -Encoding UTF8 -ErrorAction SilentlyContinue } catch { }
    $env:ORBIS_RUNTIME_DIR = $paths.RuntimeDir
    $env:ORBIS_REPO_DIR = $paths.RepoRoot
    $env:ORBIS_ADMIN_PORT = [string]$adminPort
    $env:ORBIS_TRACKING_URL = "http://127.0.0.1:8008"
    $adminProc = Start-Process -FilePath $paths.VenvPython -ArgumentList @("-u", "app.py") -WorkingDirectory $paths.ApiDir -RedirectStandardOutput $adminOut -RedirectStandardError $adminErr -WindowStyle Hidden -PassThru
    Set-Content -LiteralPath $adminPidFile -Value ([string]$adminProc.Id) -Encoding ASCII
    if (-not (Wait-HttpOk -Url $adminHealthUrl -Seconds 20 -ExpectedService "orbis-link-admin")) {
        Write-Host "Admin API failed to start on http://127.0.0.1:$adminPort." -ForegroundColor Red
        Write-Host (Get-OrbisLogTail -Path $adminErr -Lines 20) -ForegroundColor DarkYellow
        Stop-OrbisProcess -ProcessId $adminProc.Id -ExpectedName "python" | Out-Null
        Remove-Item -LiteralPath $adminPidFile -Force -ErrorAction SilentlyContinue
        exit 1
    }
    if (-not (Test-OrbisLoopbackPort -Port $adminPort)) {
        Write-Host "Security check failed: admin API is not bound only to loopback port $adminPort." -ForegroundColor Red
        Stop-OrbisProcess -ProcessId $adminProc.Id -ExpectedName "python" | Out-Null
        Remove-Item -LiteralPath $adminPidFile -Force -ErrorAction SilentlyContinue
        exit 1
    }
    Write-Host "Admin API started: http://127.0.0.1:$adminPort (PID $($adminProc.Id), loopback only)."
}

# ------------------------------------------------- Isolated tracking service ----
if (-not $SkipTrackingService) {
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "start_tracking_service.ps1")
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Isolated tracking service did not start." -ForegroundColor Red
        exit $LASTEXITCODE
    }
} else {
    Write-Host "Skipping tracking service (-SkipTrackingService)."
}

# ---------------------------------------------------------- Optional tunnel ----
if ($WithTunnel) {
    $tunnelParams = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", (Join-Path $PSScriptRoot "start_cloudflare_tunnel.ps1"), "-Mode", $TunnelMode)
    if ($PublicBaseUrl) { $tunnelParams += @("-PublicBaseUrl", $PublicBaseUrl) }
    & powershell.exe @tunnelParams
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Cloudflare Tunnel did not start; the local platform is still running." -ForegroundColor Yellow
        exit $LASTEXITCODE
    }
}

$state = Read-OrbisJson -Path $paths.TunnelState
$publicUrl = Get-OrbisProp -Object $state -Name "public_url" -Default ""
Write-Host ""
Write-Host "ORBIS platform is running:"
Write-Host "  Dashboard (private):   http://127.0.0.1:8765/#/link-analytics"
Write-Host "  Admin API (private):   http://127.0.0.1:$adminPort"
Write-Host "  Tracking service:      http://127.0.0.1:8008 (loopback only)"
if ($WithTunnel -and $publicUrl -and (Get-OrbisProp -Object $state -Name "status" -Default "") -eq "connected") {
    Write-Host "  Public tracking URL:   $publicUrl"
} else {
    Write-Host "  Public tracking URL:   not running - start start_cloudflare_tunnel.ps1"
}
Write-Host ""
Write-Host "Stop everything with: .\stop_services.ps1"
exit 0
