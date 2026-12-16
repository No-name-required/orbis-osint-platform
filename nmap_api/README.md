# ORBIS Nmap API

Local, loopback-only API that powers the **Nmap** tool in the ORBIS dashboard.

- **Real Nmap** is used when `nmap.exe` is on `PATH`, in the usual Windows
  install locations, at `tools/nmap/nmap.exe` (portable extract), or at
  `vendor/nmap/nmap.exe`.
- If Nmap is not installed, the service uses a **real built-in TCP connect
  scanner** so the UI still works. The response and the dashboard both label
  the fallback clearly.
- No shell is used. Targets, ports and options are validated before a process
  is spawned.

## Full install (Nmap + Npcap)

`nmap_api/install-nmap-admin.ps1` installs both from the official, signed
installers. It must run **elevated** and the wizards are **GUI**, not silent:

- the free Npcap edition has no silent install (silent mode is OEM-only, and
  the installer exits with code `2`), and
- a silent Nmap install refuses to run until Npcap is already installed.

Inside the Npcap wizard leave *WinPcap API-compatible Mode* ticked and uncheck
*Restrict Npcap driver's access to Administrators only*, otherwise the API
(which runs as a normal user) cannot use the driver.

With Npcap present the API reports `nmap.npcap=true` and full capabilities are
enabled: `-O` OS detection, `-sU` UDP scans, `--traceroute`, and MAC address +
manufacturer names for hosts on the local network. Verify with
`C:\Program Files (x86)\Nmap\nmap.exe -O -p 8000,80,22 127.0.0.1`.

## Portable Nmap (no admin needed)

If the installer cannot elevate, the Nmap payload can be extracted from the
official installer with 7-Zip and run from `tools/nmap`:

```powershell
7z x -tNsis nmap-7.993-setup.exe -o"tools\nmap"
```

The `-tNsis` switch is required because the Authenticode signature hides the
NSIS signature. The installed copy in `Program Files` is preferred when both
exist. Without Npcap the bundle runs in **connect mode**: version detection and
NSE scripts work, while OS detection, UDP scans and traceroute are skipped
automatically and reported as a scan warning.

## Run

```powershell
# from the OSINT 2 folder
.\nmap_api\start-nmap-api.ps1
```

The API listens on `http://127.0.0.1:8004`.

```powershell
# optional
$env:NMAP_PATH = "C:\Program Files (x86)\Nmap\nmap.exe"
python .\nmap_api\server.py --port 8004
```

## Endpoints

| Method | Path                 | Purpose                                  |
| ------ | -------------------- | ---------------------------------------- |
| GET    | `/api/health`        | Service + Nmap availability              |
| GET    | `/api/nmap/profiles` | Scan profiles and their flags            |
| POST   | `/api/nmap/scan`     | Run a scan and return parsed host/port data |

Example:

```json
{
  "target": "127.0.0.1",
  "profile": "quick",
  "ports": "",
  "top_ports": null,
  "timing": 4,
  "options": {
    "version": true,
    "os": false,
    "scripts": false,
    "no_ping": false,
    "open_only": true,
    "ipv6": false,
    "udp": false
  },
  "timeout_seconds": 120
}
```

Only scan systems you own or have **written permission** to test.
