# Starts Cloudflare Tunnel exposing ONLY the isolated tracking service
# (default http://127.0.0.1:8008) and verifies the public HTTPS endpoint before
# reporting success. Supports Quick Tunnels and named tunnels.
[CmdletBinding()]
param(
    [ValidateSet("quick", "named")][string]$Mode = "quick",
    [string]$TrackingUrl = "",
    [string]$PublicBaseUrl = "",
    [string]$TunnelName = "",
    [string]$TunnelToken = "",
    [string]$ConfigPath = "",
    [switch]$InstallCloudflared,
    [int]$VerifyTimeoutSeconds = 45
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "orbis-common.ps1")

$paths = Get-OrbisPaths -RepoRoot $PSScriptRoot
$statePath = $paths.TunnelState
$script:OrbisTunnelName = ""

if (-not $PSBoundParameters.ContainsKey("Mode") -and $env:ORBIS_TUNNEL_MODE) {
    $envMode = $env:ORBIS_TUNNEL_MODE.ToLowerInvariant()
    if ($envMode -in @("quick", "named")) { $Mode = $envMode }
}
if (-not $TrackingUrl) {
    $TrackingUrl = if ($env:ORBIS_TRACKING_URL) { $env:ORBIS_TRACKING_URL } else { "http://127.0.0.1:8008" }
}
if (-not $TunnelToken -and $env:CLOUDFLARE_TUNNEL_TOKEN) { $TunnelToken = $env:CLOUDFLARE_TUNNEL_TOKEN }
if (-not $TunnelName -and $env:CLOUDFLARE_TUNNEL_NAME) { $TunnelName = $env:CLOUDFLARE_TUNNEL_NAME }
if (-not $ConfigPath -and $env:CLOUDFLARE_TUNNEL_CONFIG) { $ConfigPath = $env:CLOUDFLARE_TUNNEL_CONFIG }
if (-not $PublicBaseUrl) {
    if ($env:ORBIS_TUNNEL_PUBLIC_URL) { $PublicBaseUrl = $env:ORBIS_TUNNEL_PUBLIC_URL }
    elseif ($env:PUBLIC_BASE_URL) { $PublicBaseUrl = $env:PUBLIC_BASE_URL }
}

$previous = Read-OrbisJson -Path $statePath
$lastSuccess = Get-OrbisProp -Object $previous -Name "last_success_at" -Default $null
$proc = $null

function Save-TunnelState {
    param(
        [string]$Status,
        [string]$PublicUrl = "",
        $PidValue = $null,
        [string]$ErrorMessage = "",
        [string]$LastSuccessAt = "",
        [string]$VerifiedAt = ""
    )
    $stateObject = [ordered]@{
        mode           = $Mode
        status         = $Status
        public_url     = if ($PublicUrl) { $PublicUrl } else { $null }
        pid            = if ($PidValue) { [int]$PidValue } else { $null }
        target         = $TrackingUrl
        error          = if ($ErrorMessage) { $ErrorMessage } else { $null }
        updated_at     = (Get-OrbisUtcNow)
        last_success_at = if ($LastSuccessAt) { $LastSuccessAt } else { $null }
        verified_at    = if ($VerifiedAt) { $VerifiedAt } else { $null }
        tunnel_name    = if ($script:OrbisTunnelName) { $script:OrbisTunnelName } else { $null }
    }
    Write-OrbisJsonAtomic -Path $statePath -Object $stateObject
}

function Fail-Tunnel {
    param([string]$Message, $Proc = $null)
    $latest = Read-OrbisJson -Path $statePath
    if ($latest -and (Get-OrbisProp -Object $latest -Name "status" -Default "") -eq "stopped") {
        Write-Host "Tunnel start was cancelled by a stop request." -ForegroundColor Yellow
        exit 0
    }
    if ($Proc -and -not $Proc.HasExited) {
        Stop-OrbisProcess -ProcessId $Proc.Id -ExpectedName "cloudflared" | Out-Null
    }
    $latestSuccess = Get-OrbisProp -Object $latest -Name "last_success_at" -Default $lastSuccess
    try {
        Save-TunnelState -Status "error" -PublicUrl "" -PidValue $null -ErrorMessage $Message -LastSuccessAt $latestSuccess
    } catch { }
    Write-Host $Message -ForegroundColor Red
    exit 1
}

# Refuse to clobber an already running tunnel.
$existingPid = [int](Get-OrbisProp -Object $previous -Name "pid" -Default 0)
if ($existingPid -gt 0 -and (Test-OrbisProcessAlive -ProcessId $existingPid -ExpectedName "cloudflared")) {
    $existingUrl = Get-OrbisProp -Object $previous -Name "public_url" -Default "(not yet verified)"
    Write-Host "Cloudflare Tunnel is already running (PID $existingPid). Public URL: $existingUrl"
    exit 0
}

# Only the isolated tracking service may be the tunnel target.
$normalizedTarget = ConvertTo-OrbisTrackingTarget -RawTarget $TrackingUrl
if (-not $normalizedTarget) {
    $expectedPort = if ($env:ORBIS_TRACKING_PORT) { $env:ORBIS_TRACKING_PORT } else { "8008" }
    Fail-Tunnel ("Refusing tunnel target '$TrackingUrl'. The tunnel may only expose the isolated tracking service at http://127.0.0.1:$expectedPort (never the admin API, dashboard or database).")
}
$TrackingUrl = $normalizedTarget

if (-not (Test-OrbisTrackingHealth -TrackingUrl $TrackingUrl)) {
    Fail-Tunnel "Local tracking service is not healthy at $TrackingUrl/healthz. Start it first with .\start_tracking_service.ps1"
}

# ------------------------------------------------------------------ cloudflared ----
$cloudflared = Find-OrbisCloudflared -RepoRoot $paths.RepoRoot
if (-not $cloudflared -and $InstallCloudflared) {
    $destDir = Join-Path $paths.RepoRoot "tools\cloudflared"
    if (-not (Test-Path -LiteralPath $destDir)) { New-Item -ItemType Directory -Path $destDir -Force | Out-Null }
    $dest = Join-Path $destDir "cloudflared.exe"
    Write-Host "cloudflared not found; downloading the official Windows binary to $dest ..."
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $script:OrbisCloudflaredDownload -OutFile $dest -TimeoutSec 180 -ErrorAction Stop
    } catch {
        Fail-Tunnel "Could not download cloudflared: $($_.Exception.Message)"
    }
    $cloudflared = Find-OrbisCloudflared -RepoRoot $paths.RepoRoot
}
if (-not $cloudflared) {
    Write-OrbisCloudflaredInstructions -RepoRoot $paths.RepoRoot
    Fail-Tunnel "cloudflared is not installed or failed verification."
}
$versionLine = ""
try {
    $versionLine = ((& $cloudflared --version 2>&1 | Select-Object -First 1) | Out-String).Trim()
} catch {
    Fail-Tunnel "cloudflared failed to execute: $($_.Exception.Message)"
}
if (-not $versionLine -or $versionLine -notmatch "cloudflared") {
    Fail-Tunnel "cloudflared did not return a valid version string."
}

# ------------------------------------------------------------------ mode config ----
$normalizedPublic = $null
$effectiveConfig = ""
if ($Mode -eq "named") {
    if (-not $PublicBaseUrl) {
        Fail-Tunnel "Named tunnel mode requires -PublicBaseUrl https://your-hostname (or ORBIS_TUNNEL_PUBLIC_URL)."
    }
    $normalizedPublic = Test-OrbisPublicBase -RawUrl $PublicBaseUrl
    if (-not $normalizedPublic) {
        Fail-Tunnel "PublicBaseUrl must be a public https origin such as https://track.example.com (localhost and private addresses are rejected)."
    }
    if ($TunnelToken) {
        $cfArgs = @("tunnel", "--no-autoupdate", "run", "--token", $TunnelToken)
        $script:OrbisTunnelName = if ($TunnelName) { $TunnelName } else { "" }
    } else {
        if (-not $TunnelName) {
            Fail-Tunnel "Named tunnel mode requires -TunnelToken, or -TunnelName with -ConfigPath (default ~/.cloudflared/config.yml)."
        }
        if (-not $ConfigPath) { $ConfigPath = Join-Path $env:USERPROFILE ".cloudflared\config.yml" }
        if (-not (Test-Path -LiteralPath $ConfigPath)) {
            Fail-Tunnel "Named tunnel config not found: $ConfigPath"
        }
        $effectiveConfig = (Resolve-Path -LiteralPath $ConfigPath).Path
        $configText = Get-Content -LiteralPath $effectiveConfig -Raw
        $serviceMatches = [regex]::Matches($configText, '(?m)^\s*service:\s*([^\r\n#]+)')
        $allowedServices = 0
        $badServices = @()
        foreach ($match in $serviceMatches) {
            $svc = $match.Groups[1].Value.Trim().Trim('"').Trim("'").Trim()
            if ($svc -match '^http_status:404$') { continue }
            if ($svc.TrimEnd('/') -eq $TrackingUrl) { $allowedServices++; continue }
            $badServices += $svc
        }
        if ($badServices.Count -gt 0) {
            Fail-Tunnel ("Refusing named tunnel config: service(s) other than $TrackingUrl found: " + ($badServices -join ", ") + ". Only the isolated tracking service may be exposed.")
        }
        if ($allowedServices -lt 1) {
            Fail-Tunnel "Named tunnel config $effectiveConfig does not route to the isolated tracking service at $TrackingUrl."
        }
        $cfArgs = @("tunnel", "--no-autoupdate", "--config", $effectiveConfig, "run", $TunnelName)
        $script:OrbisTunnelName = $TunnelName
    }
} else {
    $cfArgs = @("tunnel", "--no-autoupdate", "--url", $TrackingUrl)
}

# ------------------------------------------------------------------ start ----
try { Set-Content -LiteralPath $paths.CloudflaredOut -Value "" -Encoding UTF8 -ErrorAction SilentlyContinue } catch { }
try { Set-Content -LiteralPath $paths.CloudflaredErr -Value "" -Encoding UTF8 -ErrorAction SilentlyContinue } catch { }

Save-TunnelState -Status "starting" -PublicUrl "" -PidValue $null -ErrorMessage "" -LastSuccessAt $lastSuccess
try {
    $proc = Start-Process -FilePath $cloudflared -ArgumentList $cfArgs -WorkingDirectory $paths.RepoRoot -RedirectStandardOutput $paths.CloudflaredOut -RedirectStandardError $paths.CloudflaredErr -WindowStyle Hidden -PassThru
} catch {
    Fail-Tunnel "Could not start cloudflared: $($_.Exception.Message)"
}
Save-TunnelState -Status "starting" -PublicUrl "" -PidValue $proc.Id -ErrorMessage "" -LastSuccessAt $lastSuccess

# ------------------------------------------------------------------ public URL ----
$publicUrl = ""
if ($Mode -eq "named") {
    $publicUrl = $normalizedPublic
} else {
    $urlDeadline = (Get-Date).AddSeconds(40)
    while ((Get-Date) -lt $urlDeadline) {
        $current = Read-OrbisJson -Path $statePath
        if ($current -and (Get-OrbisProp -Object $current -Name "status" -Default "") -eq "stopped") {
            Stop-OrbisProcess -ProcessId $proc.Id -ExpectedName "cloudflared" | Out-Null
            Write-Host "Tunnel start cancelled by stop request." -ForegroundColor Yellow
            exit 0
        }
        if ($proc.HasExited) { break }
        $outText = ""
        $errText = ""
        try { $outText = [string](Get-Content -LiteralPath $paths.CloudflaredOut -Raw -ErrorAction SilentlyContinue) } catch { }
        try { $errText = [string](Get-Content -LiteralPath $paths.CloudflaredErr -Raw -ErrorAction SilentlyContinue) } catch { }
        $allText = $outText + "`n" + $errText
        $urlMatch = [regex]::Match($allText, 'https://[a-zA-Z0-9-]+\.trycloudflare\.com')
        if ($urlMatch.Success) {
            $publicUrl = $urlMatch.Value.ToLowerInvariant()
            break
        }
        Start-Sleep -Milliseconds 400
    }
    if (-not $publicUrl) {
        $tail = Get-OrbisLogTail -Path $paths.CloudflaredErr -Lines 15
        if (-not $tail) { $tail = Get-OrbisLogTail -Path $paths.CloudflaredOut -Lines 15 }
        $message = "cloudflared did not publish a trycloudflare.com URL within 40 seconds."
        if ($tail) { $message += "`n" + $tail }
        Fail-Tunnel -Message $message -Proc $proc
    }
}

Save-TunnelState -Status "starting" -PublicUrl $publicUrl -PidValue $proc.Id -ErrorMessage "" -LastSuccessAt $lastSuccess

# ------------------------------------------------------------------ verify public HTTPS ----
$deadline = (Get-Date).AddSeconds($VerifyTimeoutSeconds)
$verified = $false
$lastVerifyError = "Public endpoint verification did not complete."
while ((Get-Date) -lt $deadline) {
    $current = Read-OrbisJson -Path $statePath
    if ($current -and (Get-OrbisProp -Object $current -Name "status" -Default "") -eq "stopped") {
        Stop-OrbisProcess -ProcessId $proc.Id -ExpectedName "cloudflared" | Out-Null
        Write-Host "Tunnel start cancelled by stop request." -ForegroundColor Yellow
        exit 0
    }
    if ($proc.HasExited) {
        $lastVerifyError = "cloudflared exited before the public endpoint could be verified."
        break
    }
    $health = Get-OrbisJson -Url ($publicUrl + "/healthz") -TimeoutSec 6
    if ($null -ne $health -and $health.status -eq "ok" -and $health.service -eq "orbis-tracking") {
        $rootCode = Get-OrbisHttpStatusCode -Url ($publicUrl + "/") -TimeoutSec 6
        $linksCode = Get-OrbisHttpStatusCode -Url ($publicUrl + "/api/links") -TimeoutSec 6
        $tunnelCode = Get-OrbisHttpStatusCode -Url ($publicUrl + "/api/tunnel/status") -TimeoutSec 6
        if ($rootCode -eq 200 -or $linksCode -eq 200 -or $tunnelCode -eq 200) {
            Fail-Tunnel -Message "Security check failed: a private or admin route returned HTTP 200 at $publicUrl. The tunnel was stopped." -Proc $proc
        }
        if ($rootCode -eq 404 -and $linksCode -eq 404 -and $tunnelCode -eq 404) {
            $verified = $true
            break
        }
        $lastVerifyError = "Unexpected public route responses (root=$rootCode, /api/links=$linksCode, /api/tunnel/status=$tunnelCode)."
    } else {
        $lastVerifyError = "Public /healthz did not confirm the isolated tracking service yet."
    }
    Start-Sleep -Milliseconds 900
}

if (-not $verified) {
    Fail-Tunnel -Message ("Public HTTPS verification failed for $publicUrl within $VerifyTimeoutSeconds seconds. $lastVerifyError") -Proc $proc
}

$verifiedAt = Get-OrbisUtcNow
Save-TunnelState -Status "connected" -PublicUrl $publicUrl -PidValue $proc.Id -ErrorMessage "" -LastSuccessAt $verifiedAt -VerifiedAt $verifiedAt
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText((Join-Path $paths.RuntimeDir "public_base_url.txt"), $publicUrl + "`n", $utf8NoBom)

Write-Host "Cloudflare Tunnel connected and verified." -ForegroundColor Green
Write-Host "  Mode:            $Mode"
Write-Host "  Public URL:      $publicUrl"
Write-Host "  Tunnel target:   $TrackingUrl (isolated tracking service only)"
Write-Host "  cloudflared:     $versionLine"
Write-Host "  Process PID:     $($proc.Id)"
Write-Host "  Last verified:   $verifiedAt"
Write-Host ""
Write-Host "The ORBIS dashboard, admin API and database remain private on localhost."
Write-Host "Restarting a Quick Tunnel changes the public URL; the admin API automatically uses the newly verified URL."
Write-Host "Stop the tunnel with: .\stop_services.ps1 -TunnelOnly"
exit 0
