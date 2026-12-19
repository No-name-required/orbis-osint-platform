# Stops ORBIS services started by the PowerShell scripts.
# Default: stops tunnel, isolated tracking service, admin API and UI server.
# -TunnelOnly stops only Cloudflare Tunnel; -TrackingOnly stops only port 8008.
[CmdletBinding()]
param(
    [switch]$TunnelOnly,
    [switch]$TrackingOnly
)

$ErrorActionPreference = "Continue"
. (Join-Path $PSScriptRoot "orbis-common.ps1")

$paths = Get-OrbisPaths -RepoRoot $PSScriptRoot
$doTunnel = $TunnelOnly -or (-not $TrackingOnly)
$doTracking = $TrackingOnly -or (-not $TunnelOnly)
$doPlatform = (-not $TunnelOnly) -and (-not $TrackingOnly)

function Get-OrbisCommandLine {
    param([int]$ProcessId)
    try {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction Stop
        if ($p) { return [string]$p.CommandLine }
    } catch { }
    return ""
}

function Read-OrbisPidFile {
    param([string]$Path)
    try {
        if (-not (Test-Path -LiteralPath $Path)) { return 0 }
        $raw = (Get-Content -LiteralPath $Path -Raw -ErrorAction Stop).Trim()
        if ($raw -match '^\d+$') { return [int]$raw }
    } catch { }
    return 0
}

$stoppedItems = New-Object System.Collections.Generic.List[string]

# ------------------------------------------------------------------ tunnel ----
if ($doTunnel) {
    $state = Read-OrbisJson -Path $paths.TunnelState
    $tunnelPid = 0
    if ($state) { $tunnelPid = [int](Get-OrbisProp -Object $state -Name "pid" -Default 0) }
    $wasRunning = $false
    if ($tunnelPid -gt 0 -and (Test-OrbisProcessAlive -ProcessId $tunnelPid -ExpectedName "cloudflared")) {
        $wasRunning = $true
        Stop-OrbisProcess -ProcessId $tunnelPid -ExpectedName "cloudflared" | Out-Null
        $stoppedItems.Add("Cloudflare Tunnel (PID $tunnelPid)")
    }

    # If a start script is still waiting, cancel it and any tracking-targeted cloudflared it spawned.
    try {
        Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue | Where-Object {
            $_.CommandLine -and $_.CommandLine -like "*start_cloudflare_tunnel.ps1*"
        } | ForEach-Object {
            Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        }
    } catch { }
    try {
        Get-CimInstance Win32_Process -Filter "Name='cloudflared.exe'" -ErrorAction SilentlyContinue | Where-Object {
            $_.CommandLine -and ($_.CommandLine -like "*127.0.0.1:8008*" -or $_.CommandLine -like "*localhost:8008*")
        } | ForEach-Object {
            if (Test-OrbisProcessAlive -ProcessId $_.ProcessId -ExpectedName "cloudflared") {
                Stop-OrbisProcess -ProcessId $_.ProcessId -ExpectedName "cloudflared" | Out-Null
                if (-not $wasRunning) { $stoppedItems.Add("Cloudflare Tunnel (PID $($_.ProcessId))"); $wasRunning = $true }
            }
        }
    } catch { }

    if ($state) {
        $lastSuccess = Get-OrbisProp -Object $state -Name "last_success_at" -Default $null
        $newState = [ordered]@{
            mode            = Get-OrbisProp -Object $state -Name "mode" -Default $null
            status          = "stopped"
            public_url      = $null
            pid             = $null
            target          = Get-OrbisProp -Object $state -Name "target" -Default "http://127.0.0.1:8008"
            error           = $null
            updated_at      = (Get-OrbisUtcNow)
            last_success_at = $lastSuccess
            verified_at     = $null
            tunnel_name     = Get-OrbisProp -Object $state -Name "tunnel_name" -Default $null
        }
        try { Write-OrbisJsonAtomic -Path $paths.TunnelState -Object $newState } catch { Write-Host "Warning: could not update tunnel state." -ForegroundColor Yellow }
    }
    Remove-Item -LiteralPath (Join-Path $paths.RuntimeDir "public_base_url.txt") -Force -ErrorAction SilentlyContinue
    if ($wasRunning) {
        Write-Host "Cloudflare Tunnel stopped."
    } else {
        if ($state) { Write-Host "Cloudflare Tunnel is not running (state marked stopped)." }
        else { Write-Host "Cloudflare Tunnel is not running." }
    }
}

# -------------------------------------------------------- tracking service ----
if ($doTracking) {
    $trackingPidFile = Join-Path $paths.RuntimeDir "tracking.pid"
    $trackingPid = Read-OrbisPidFile -Path $trackingPidFile
    $killed = $false
    if ($trackingPid -gt 0 -and (Test-OrbisProcessAlive -ProcessId $trackingPid -ExpectedName "python")) {
        $cmd = Get-OrbisCommandLine -ProcessId $trackingPid
        if (-not $cmd -or $cmd -like "*tracking_service.py*") {
            Stop-OrbisProcess -ProcessId $trackingPid -ExpectedName "python" | Out-Null
            $stoppedItems.Add("Tracking service (PID $trackingPid)")
            $killed = $true
        }
    }
    $listener = Get-OrbisPortListener -Port 8008
    if ($null -ne $listener) {
        $listenerPid = [int]$listener.OwningProcess
        $cmd = Get-OrbisCommandLine -ProcessId $listenerPid
        if ($cmd -like "*tracking_service.py*") {
            Stop-OrbisProcess -ProcessId $listenerPid -ExpectedName "python" | Out-Null
            $stoppedItems.Add("Tracking service (PID $listenerPid)")
            $killed = $true
        } else {
            Write-Host "Port 8008 is in use by PID $listenerPid, which is not the ORBIS tracking service; left untouched." -ForegroundColor Yellow
        }
    }
    Remove-Item -LiteralPath $trackingPidFile -Force -ErrorAction SilentlyContinue
    if (-not $killed) { Write-Host "Tracking service is not running." }
}

# -------------------------------------------------------- admin API and UI ----
if ($doPlatform) {
    $adminPidFile = Join-Path $paths.RuntimeDir "admin-api.pid"
    $adminPid = Read-OrbisPidFile -Path $adminPidFile
    $killed = $false
    if ($adminPid -gt 0 -and (Test-OrbisProcessAlive -ProcessId $adminPid -ExpectedName "python")) {
        $cmd = Get-OrbisCommandLine -ProcessId $adminPid
        if (-not $cmd -or $cmd -like "*app.py*") {
            Stop-OrbisProcess -ProcessId $adminPid -ExpectedName "python" | Out-Null
            $stoppedItems.Add("Admin API (PID $adminPid)")
            $killed = $true
        }
    }
    $listener = Get-OrbisPortListener -Port 8007
    if ($null -ne $listener) {
        $listenerPid = [int]$listener.OwningProcess
        $cmd = Get-OrbisCommandLine -ProcessId $listenerPid
        if ($cmd -like "*app.py*" -and $cmd -like "*python*") {
            Stop-OrbisProcess -ProcessId $listenerPid -ExpectedName "python" | Out-Null
            $stoppedItems.Add("Admin API (PID $listenerPid)")
            $killed = $true
        } else {
            Write-Host "Port 8007 is in use by PID $listenerPid, which is not the ORBIS admin API; left untouched." -ForegroundColor Yellow
        }
    }
    Remove-Item -LiteralPath $adminPidFile -Force -ErrorAction SilentlyContinue
    if (-not $killed) { Write-Host "Admin API is not running." }

    $uiPidFile = Join-Path $paths.RuntimeDir "ui.pid"
    $uiPid = Read-OrbisPidFile -Path $uiPidFile
    $killed = $false
    if ($uiPid -gt 0 -and (Test-OrbisProcessAlive -ProcessId $uiPid -ExpectedName "python")) {
        $cmd = Get-OrbisCommandLine -ProcessId $uiPid
        if (-not $cmd -or $cmd -like "*http.server*") {
            Stop-OrbisProcess -ProcessId $uiPid -ExpectedName "python" | Out-Null
            $stoppedItems.Add("UI server (PID $uiPid)")
            $killed = $true
        }
    }
    $listener = Get-OrbisPortListener -Port 8765
    if ($null -ne $listener) {
        $listenerPid = [int]$listener.OwningProcess
        $cmd = Get-OrbisCommandLine -ProcessId $listenerPid
        if ($cmd -like "*http.server*" -and $cmd -like "*8765*") {
            Stop-OrbisProcess -ProcessId $listenerPid -ExpectedName "python" | Out-Null
            $stoppedItems.Add("UI server (PID $listenerPid)")
            $killed = $true
        } else {
            Write-Host "Port 8765 is in use by PID $listenerPid, which is not the ORBIS UI server; left untouched." -ForegroundColor Yellow
        }
    }
    Remove-Item -LiteralPath $uiPidFile -Force -ErrorAction SilentlyContinue
    if (-not $killed) { Write-Host "UI server is not running." }
}

Write-Host ""
if ($stoppedItems.Count -gt 0) {
    Write-Host "Stopped: $($stoppedItems -join ', ')."
} else {
    Write-Host "No matching ORBIS services were running."
}
exit 0
