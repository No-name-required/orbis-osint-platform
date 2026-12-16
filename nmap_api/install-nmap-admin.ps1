# Full Nmap + Npcap install, GUI mode (free edition has no silent install).
# One UAC approval, then two wizards to click through.
$ErrorActionPreference = "Continue"
$log = Join-Path $env:TEMP "nmap-admin-install.log"
if (Test-Path $log) { Remove-Item $log -Force }
function Log($m) {
  $line = "{0}  {1}" -f (Get-Date -Format "HH:mm:ss"), $m
  Add-Content -Path $log -Value $line -Encoding utf8
  Write-Host $line
}

Log "=== Nmap + Npcap install (GUI) start ==="
$elevated = (whoami /groups | Select-String 'S-1-16-12288') -ne $null
Log "user=$env:USERNAME elevated=$elevated"
if (-not $elevated) { Log "ABORT: not elevated"; exit 1 }

$npcap = "C:\Users\localuser\Downloads\npcap-1.90.exe"
$setup = "C:\Users\localuser\Downloads\nmap-7.993-setup.exe"

if (Test-Path "C:\Windows\System32\wpcap.dll") {
  Log "Npcap already present, skipping wizard"
} else {
  Log "opening Npcap wizard (waiting for you to click through)..."
  $p = Start-Process -FilePath $npcap -Wait -PassThru
  Log "npcap wizard exit=$($p.ExitCode)"
}

Start-Sleep -Seconds 4
Get-Service npcap, npf -ErrorAction SilentlyContinue | ForEach-Object {
  Log "service $($_.Name) status=$($_.Status) start=$($_.StartType)"
}
Log "wpcap.dll=$(Test-Path 'C:\Windows\System32\wpcap.dll') Packet.dll=$(Test-Path 'C:\Windows\System32\Packet.dll')"

if (-not (Get-Service npcap -ErrorAction SilentlyContinue)) {
  Log "Npcap not installed; not starting Nmap wizard"
} else {
  $targets = @("C:\Program Files (x86)\Nmap\nmap.exe", "C:\Program Files\Nmap\nmap.exe")
  if ($targets | Where-Object { Test-Path $_ }) {
    Log "Nmap already installed, skipping wizard"
  } else {
    Log "opening Nmap wizard (waiting for you to click through)..."
    $p = Start-Process -FilePath $setup -Wait -PassThru
    Log "nmap wizard exit=$($p.ExitCode)"
  }
}

Start-Sleep -Seconds 6
$nmap = "C:\Program Files (x86)\Nmap\nmap.exe"
if (-not (Test-Path $nmap)) { $nmap = "C:\Program Files\Nmap\nmap.exe" }
Log "nmap installed=$(Test-Path $nmap) path=$nmap"

if (Test-Path $nmap) {
  Log "--- version ---"
  Log ((& $nmap --version 2>&1 | Out-String).Trim())
  Log "--- OS detection test ---"
  Log ((& $nmap -O -T4 -p 8000 127.0.0.1 2>&1 | Out-String).Trim())
  Log "--- UDP test ---"
  Log ((& $nmap -sU -p 53 127.0.0.1 2>&1 | Out-String).Trim())
  Log "--- traceroute test ---"
  Log ((& $nmap --traceroute -p 80 127.0.0.1 2>&1 | Out-String).Trim())
}
Log "=== done ==="
