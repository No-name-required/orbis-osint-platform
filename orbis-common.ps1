# Shared helpers for ORBIS Windows PowerShell scripts (compatible with 5.1).
# Dot-source this file from scripts in the repository root.

$script:OrbisCloudflaredDownload = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"

function Get-OrbisPaths {
    param([Parameter(Mandatory = $true)][string]$RepoRoot)
    $repo = (Resolve-Path -LiteralPath $RepoRoot).Path
    $runtime = if ($env:ORBIS_RUNTIME_DIR) { $env:ORBIS_RUNTIME_DIR } else { Join-Path $repo ".run" }
    if (-not (Test-Path -LiteralPath $runtime)) {
        New-Item -ItemType Directory -Path $runtime -Force | Out-Null
    }
    $apiDir = if ($env:ORBIS_API_DIR) { $env:ORBIS_API_DIR } else { Join-Path (Split-Path -Parent $repo) "APIS\API IP link" }
    $venvPython = Join-Path $apiDir ".venv\Scripts\python.exe"
    return [pscustomobject]@{
        RepoRoot       = $repo
        RuntimeDir     = $runtime
        ApiDir         = $apiDir
        VenvPython     = $venvPython
        TrackingScript = Join-Path $apiDir "tracking_service.py"
        AdminScript    = Join-Path $apiDir "app.py"
        TunnelState    = Join-Path $runtime "tunnel-state.json"
        CloudflaredOut = Join-Path $runtime "cloudflared.out.log"
        CloudflaredErr = Join-Path $runtime "cloudflared.err.log"
    }
}

function Get-OrbisUtcNow {
    return [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ss.ffffffZ")
}

function Read-OrbisJson {
    param([Parameter(Mandatory = $true)][string]$Path)
    try {
        if (-not (Test-Path -LiteralPath $Path)) { return $null }
        $raw = Get-Content -LiteralPath $Path -Raw -ErrorAction Stop
        if (-not $raw -or -not $raw.Trim()) { return $null }
        return ($raw | ConvertFrom-Json -ErrorAction Stop)
    } catch {
        return $null
    }
}

function Write-OrbisJsonAtomic {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)]$Object
    )
    $dir = Split-Path -Parent $Path
    if ($dir -and -not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    $json = ($Object | ConvertTo-Json -Depth 8) + "`n"
    $encoding = New-Object System.Text.UTF8Encoding($false)
    $tmp = "$Path.tmp.$PID"
    [System.IO.File]::WriteAllText($tmp, $json, $encoding)
    $done = $false
    for ($i = 0; $i -lt 10; $i++) {
        try {
            if (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Force -ErrorAction Stop }
            Move-Item -LiteralPath $tmp -Destination $Path -Force -ErrorAction Stop
            $done = $true
            break
        } catch {
            Start-Sleep -Milliseconds 60
        }
    }
    if (-not $done) {
        try { [System.IO.File]::WriteAllText($Path, $json, $encoding); $done = $true } catch { }
        try { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue } } catch { }
    }
    if (-not $done) { throw "Could not write $Path" }
}

function Get-OrbisProp {
    param($Object, [string]$Name, $Default = $null)
    if ($null -eq $Object) { return $Default }
    $prop = $Object.PSObject.Properties[$Name]
    if ($null -eq $prop) { return $Default }
    if ($null -eq $prop.Value) { return $Default }
    return $prop.Value
}

function Test-OrbisProcessAlive {
    param([int]$ProcessId, [string]$ExpectedName = "")
    if ($ProcessId -le 0) { return $false }
    $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $proc) { return $false }
    if ($ExpectedName) {
        if ($proc.ProcessName -notlike "*$ExpectedName*") { return $false }
    }
    return $true
}

function Stop-OrbisProcess {
    param([int]$ProcessId, [string]$ExpectedName = "", [int]$WaitSeconds = 5)
    if ($ProcessId -le 0) { return $false }
    if (-not (Test-OrbisProcessAlive -ProcessId $ProcessId -ExpectedName $ExpectedName)) { return $false }
    try { Stop-Process -Id $ProcessId -Force -ErrorAction Stop } catch { }
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $deadline) {
        if (-not (Test-OrbisProcessAlive -ProcessId $ProcessId -ExpectedName $ExpectedName)) { return $true }
        Start-Sleep -Milliseconds 120
    }
    try {
        & taskkill.exe /PID $ProcessId /T /F 2>$null | Out-Null
    } catch { }
    Start-Sleep -Milliseconds 250
    return (-not (Test-OrbisProcessAlive -ProcessId $ProcessId -ExpectedName $ExpectedName))
}

function Get-OrbisPortListener {
    param([Parameter(Mandatory = $true)][int]$Port)
    try {
        return (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1)
    } catch {
        return $null
    }
}

function Test-OrbisLoopbackPort {
    param([Parameter(Mandatory = $true)][int]$Port)
    $listener = Get-OrbisPortListener -Port $Port
    if ($null -eq $listener) { return $false }
    $addr = [string]$listener.LocalAddress
    return ($addr -eq "127.0.0.1" -or $addr -eq "::1")
}

function Get-OrbisJson {
    param([Parameter(Mandatory = $true)][string]$Url, [int]$TimeoutSec = 4)
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $resp = Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec $TimeoutSec -Headers @{ "Cache-Control" = "no-cache" } -ErrorAction Stop
        if ([int]$resp.StatusCode -ne 200) { return $null }
        return ($resp.Content | ConvertFrom-Json -ErrorAction Stop)
    } catch {
        return $null
    }
}

function Test-OrbisTrackingHealth {
    param([Parameter(Mandatory = $true)][string]$TrackingUrl, [int]$TimeoutSec = 3)
    $data = Get-OrbisJson -Url ($TrackingUrl.TrimEnd("/") + "/healthz") -TimeoutSec $TimeoutSec
    if ($null -eq $data) { return $false }
    return ($data.status -eq "ok" -and $data.service -eq "orbis-tracking")
}

function Get-OrbisHttpStatusCode {
    param([Parameter(Mandatory = $true)][string]$Url, [int]$TimeoutSec = 6)
    try {
        $resp = Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec $TimeoutSec -Headers @{ "Cache-Control" = "no-cache" } -ErrorAction Stop
        return [int]$resp.StatusCode
    } catch [System.Net.WebException] {
        if ($null -ne $_.Exception.Response) {
            try { return [int]$_.Exception.Response.StatusCode } catch { return 0 }
        }
        return 0
    } catch {
        return 0
    }
}

function Get-OrbisLogTail {
    param([string]$Path, [int]$Lines = 12)
    try {
        if (-not (Test-Path -LiteralPath $Path)) { return "" }
        return ((Get-Content -LiteralPath $Path -Tail $Lines -ErrorAction Stop) -join "`n")
    } catch {
        return ""
    }
}

function Find-OrbisCloudflared {
    param([Parameter(Mandatory = $true)][string]$RepoRoot)
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($env:CLOUDFLARED_PATH) { $candidates.Add($env:CLOUDFLARED_PATH) }
    $cmd = Get-Command cloudflared.exe -ErrorAction SilentlyContinue
    if ($cmd) { $candidates.Add($cmd.Source) }
    $cmd2 = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cmd2) { $candidates.Add($cmd2.Source) }
    $candidates.Add((Join-Path $RepoRoot "tools\cloudflared\cloudflared.exe"))
    if (${env:ProgramFiles(x86)}) { $candidates.Add((Join-Path ${env:ProgramFiles(x86)} "cloudflared\cloudflared.exe")) }
    if ($env:ProgramFiles) { $candidates.Add((Join-Path $env:ProgramFiles "cloudflared\cloudflared.exe")) }
    if ($env:LOCALAPPDATA) { $candidates.Add((Join-Path $env:LOCALAPPDATA "cloudflared\cloudflared.exe")) }
    foreach ($candidate in $candidates) {
        if (-not $candidate) { continue }
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
        try {
            $versionOutput = & $candidate --version 2>&1
            if ($LASTEXITCODE -eq 0 -and (($versionOutput | Out-String) -match "cloudflared")) {
                return (Resolve-Path -LiteralPath $candidate).Path
            }
        } catch { }
    }
    return $null
}

function Write-OrbisCloudflaredInstructions {
    param([Parameter(Mandatory = $true)][string]$RepoRoot)
    Write-Host ""
    Write-Host "cloudflared was not found or failed verification." -ForegroundColor Yellow
    Write-Host "Install it with one of these options, then rerun this script:"
    Write-Host ""
    Write-Host "  Option A - winget:"
    Write-Host "    winget install --id Cloudflare.cloudflared -e"
    Write-Host ""
    Write-Host "  Option B - download the official Windows binary into this project:"
    Write-Host "    New-Item -ItemType Directory -Force `"$RepoRoot\tools\cloudflared`" | Out-Null"
    Write-Host "    Invoke-WebRequest -Uri `"$script:OrbisCloudflaredDownload`" -OutFile `"$RepoRoot\tools\cloudflared\cloudflared.exe`""
    Write-Host ""
    Write-Host "  Verify with:"
    Write-Host "    & `"$RepoRoot\tools\cloudflared\cloudflared.exe`" --version"
    Write-Host ""
    Write-Host "Or rerun start_cloudflare_tunnel.ps1 with -InstallCloudflared to download it automatically."
}

function ConvertTo-OrbisTrackingTarget {
    param([Parameter(Mandatory = $true)][string]$RawTarget)
    $expectedPort = if ($env:ORBIS_TRACKING_PORT) { [int]$env:ORBIS_TRACKING_PORT } else { 8008 }
    $uri = $null
    if (-not [Uri]::TryCreate($RawTarget, [UriKind]::Absolute, [ref]$uri)) { return $null }
    if ($uri.Scheme -ne "http") { return $null }
    if ($uri.Host -notin @("127.0.0.1", "localhost", "::1")) { return $null }
    if ($uri.Port -ne $expectedPort) { return $null }
    if ($uri.AbsolutePath -ne "/" -and $uri.AbsolutePath -ne "") { return $null }
    return "http://127.0.0.1:$expectedPort"
}

function Test-OrbisPublicBase {
    param([Parameter(Mandatory = $true)][string]$RawUrl)
    $uri = $null
    if (-not [Uri]::TryCreate($RawUrl.Trim(), [UriKind]::Absolute, [ref]$uri)) { return $null }
    if ($uri.Scheme -ne "https") { return $null }
    if ($uri.UserInfo) { return $null }
    if ($uri.AbsolutePath -ne "/" -and $uri.AbsolutePath -ne "") { return $null }
    if ($uri.Query -or $uri.Fragment) { return $null }
    $hostName = $uri.Host.TrimEnd(".").ToLowerInvariant()
    if (-not $hostName -or $hostName -eq "localhost" -or $hostName.EndsWith(".localhost") -or $hostName.EndsWith(".local") -or $hostName.EndsWith(".internal") -or -not $hostName.Contains(".")) { return $null }
    $ip = $null
    if ([System.Net.IPAddress]::TryParse($hostName, [ref]$ip)) {
        if ($ip.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork) {
            $b = $ip.GetAddressBytes()
            if ($b[0] -eq 10 -or $b[0] -eq 127 -or $b[0] -eq 0 -or ($b[0] -eq 169 -and $b[1] -eq 254) -or ($b[0] -eq 172 -and $b[1] -ge 16 -and $b[1] -le 31) -or ($b[0] -eq 192 -and $b[1] -eq 168)) { return $null }
        } else {
            if ([System.Net.IPAddress]::IsLoopback($ip) -or $ip.IsIPv6LinkLocal -or $ip.IsIPv6SiteLocal -or $ip.IsIPv6Multicast) { return $null }
        }
        return $null
    }
    $portPart = if ($uri.IsDefaultPort -or $uri.Port -eq 443) { "" } else { ":" + $uri.Port }
    return "https://$hostName$portPart"
}
