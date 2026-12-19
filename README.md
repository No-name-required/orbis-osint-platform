# ORBIS OSINT Platform

Local-first OSINT dashboard (`index.html`) with Email / Username / Phone lookup,
Face Lookup, Location lookup, Police Lookup, Nmap, License Plate, Discord and a
consent-based **Link Analytics** module built with Python Flask and SQLite.

Link Analytics runs as two loopback-only services inside the same ORBIS shell:

| Component | Address | Exposure |
|---|---|---|
| Dashboard UI (`index.html`) | `http://127.0.0.1:8765` | Private, loopback only |
| Admin API (`app.py`) | `http://127.0.0.1:8007` | Private, never tunneled |
| Isolated tracking service (`tracking_service.py`) | `http://127.0.0.1:8008` | The **only** service exposed, via Cloudflare Tunnel |
| SQLite database (`..\APIS\API IP link\iplink.db`) | local file | Never exposed |
| Runtime files (`.run/pids`, logs, `tunnel-state.json`) | local files | Never exposed |

The Link Analytics UI stays inside the existing sidebar/content shell using
hash routing (`#/link-analytics`); there is no separate frontend app or
standalone dashboard. Existing modules are unchanged.

## Requirements

- Windows 10/11 with **Windows PowerShell 5.1** (scripts are PS 5.1 compatible).
- Python 3.10+ (the `python` command on `PATH` serves the static UI).
- A Python virtual environment for the Link Analytics backend at
  `..\APIS\API IP link\.venv` with Flask installed.
- `cloudflared` for public HTTPS tracking links. The scripts look for it on
  `PATH`, in `tools\cloudflared\cloudflared.exe`, and common install locations,
  or download the official binary when run with `-InstallCloudflared`.
- Optional: Node.js for `node --check` on the inline UI script.

## First-time setup (PowerShell)

```powershell
cd "C:\Users\localuser\Downloads\OSINT 2"

# 1. Link Analytics backend virtual environment
python -m venv "..\APIS\API IP link\.venv"
& "..\APIS\API IP link\.venv\Scripts\python.exe" -m pip install -r "..\APIS\API IP link\requirements.txt"

# 2. Check or download cloudflared into tools\cloudflared\cloudflared.exe
& ".\tools\cloudflared\cloudflared.exe" --version
# If missing, either let the tunnel script download it (start_platform/start_cloudflare_tunnel with -InstallCloudflared)
# or install it with: winget install --id Cloudflare.cloudflared -e
```

The other ORBIS modules (Email, Face, Location, Police, Nmap, License Plate,
Discord) keep their own existing backends and environment configuration.

## Start and stop

```powershell
# Start UI (8765), private admin API (8007) and isolated tracking service (8008)
.\start_platform.ps1

# Start everything and immediately open a public Quick Tunnel
.\start_platform.ps1 -WithTunnel

# Or start the platform first and the tunnel separately
.\start_tracking_service.ps1                  # isolated visitor service on 8008
.\start_cloudflare_tunnel.ps1 -Mode quick     # add -InstallCloudflared once if needed

# Stop only the tunnel (platform keeps running)
.\stop_services.ps1 -TunnelOnly

# Stop only the tracking service
.\stop_services.ps1 -TrackingOnly

# Stop tunnel, tracking service, admin API and UI (unrelated processes are left alone)
.\stop_services.ps1
```

Open the dashboard at `http://127.0.0.1:8765/` and choose **Link Analytics** in
the Tools sidebar (or open `http://127.0.0.1:8765/#/link-analytics`). The back
button and browser Back/Forward stay inside the app.

### PowerShell scripts

| Script | Purpose | Key parameters |
|---|---|---|
| `start_platform.ps1` | Starts UI + admin API + tracking service | `-WithTunnel`, `-TunnelMode quick\|named`, `-PublicBaseUrl`, `-SkipTrackingService` |
| `start_tracking_service.ps1` | Starts only the isolated tracking service | `-ApiDir`, `-Port` (or `ORBIS_TRACKING_PORT`) |
| `start_cloudflare_tunnel.ps1` | Starts and verifies Cloudflare Tunnel targeting only `127.0.0.1:8008` | `-Mode quick\|named`, `-PublicBaseUrl`, `-TunnelToken`, `-TunnelName`, `-ConfigPath`, `-InstallCloudflared`, `-VerifyTimeoutSeconds` |
| `stop_services.ps1` | Stops the tunnel and/or platform processes it started | `-TunnelOnly`, `-TrackingOnly` |
| `orbis-common.ps1` | Shared helpers (paths, process checks, health, cloudflared discovery) | Dot-sourced by the other scripts |

Runtime state is written to `.run/` (`ui.pid`, `admin-api.pid`,
`tracking.pid`, `tunnel-state.json`, and service/tunnel logs).

## Public tracking endpoint and Cloudflare Tunnel

Shareable tracking URLs are only produced from a verified **public HTTPS**
origin. Localhost, loopback, private, link-local and non-global addresses are
rejected; the UI never falls back to a localhost URL and disables copy buttons
until a valid endpoint exists.

Resolution order:

1. A connected Cloudflare Tunnel whose public HTTPS URL has been verified by the
   admin API (checks the tunnel process and probes the public `/healthz`).
2. An explicit `PUBLIC_BASE_URL` environment variable, or `-PublicBaseUrl` /
   `ORBIS_TUNNEL_PUBLIC_URL` for named tunnels, after the same public-HTTPS
   validation (origin only: no path, query, fragment or credentials).

When no verified public endpoint exists, `POST /api/create` returns `503`
(`public_endpoint_unavailable`) and links have `tracking_url: null`.

### Quick Tunnel (no Cloudflare account)

```powershell
.\start_cloudflare_tunnel.ps1 -Mode quick
```

- `cloudflared` runs as `tunnel --no-autoupdate --url http://127.0.0.1:8008`.
- The script waits for a `https://*.trycloudflare.com` URL, verifies the live
  public `/healthz`, and records the URL in `.run/tunnel-state.json`.
- Restarting a Quick Tunnel assigns a new hostname. The admin API detects the
  new verified URL and existing links automatically switch to it. The UI
  refreshes the endpoint and clears stale "New tracking URL" boxes.

### Named Tunnel (stable hostname)

Point the Cloudflare named tunnel ingress only at the tracking service:

```yaml
# %USERPROFILE%\.cloudflared\config.yml
tunnel: <your-tunnel-name-or-id>
credentials-file: C:\Users\<you>\.cloudflared\<tunnel-id>.json
ingress:
  - hostname: track.example.com
    service: http://127.0.0.1:8008
  - service: http_status:404
```

Then start with either a tunnel token or a name/config pair, plus the public
origin:

```powershell
.\start_cloudflare_tunnel.ps1 -Mode named -TunnelName orbis-track `
  -ConfigPath "$env:USERPROFILE\.cloudflared\config.yml" `
  -PublicBaseUrl https://track.example.com

# Token-based alternative
.\start_cloudflare_tunnel.ps1 -Mode named -TunnelToken $env:CLOUDFLARE_TUNNEL_TOKEN `
  -PublicBaseUrl https://track.example.com
```

The script rejects named configs that route to anything other than the local
tracking service (besides `http_status:404`). Environment fallbacks:
`CLOUDFLARE_TUNNEL_TOKEN`, `CLOUDFLARE_TUNNEL_NAME`, `CLOUDFLARE_TUNNEL_CONFIG`,
`ORBIS_TUNNEL_PUBLIC_URL`.

### Link Analytics dashboard

The **Link Analytics** view in `index.html` includes:

- **Public endpoint card**: tunnel status indicator, current public HTTPS URL
  with copy button, tracking-service health, Quick/Named mode selector,
  Start/Stop tunnel controls, last successful connection, `cloudflared` version
  or install hint, and a clear error box.
- **New tracking link form**: destination `http(s)` URL, optional expiry
  (1–3650 days), and a "New tracking URL" box that is cleared when the endpoint
  changes or the link is deleted.
- **Links table**: destination, clicks, created, expires (with expired badge),
  last click, copy URL, stats filter, delete. Copy is disabled when no verified
  public URL exists.
- **Consented analytics**: KPI cards, country/region/browser/device breakdowns,
  link filter, recent consented clicks and **Export CSV** of consented clicks.

## Security and privacy

- **Service isolation**: the admin API, dashboard, SQLite database and other
  modules stay on loopback. `app.py` and `tracking_service.py` refuse non-loopback
  bind addresses. The tracking service only serves `/healthz`, `/robots.txt`
  and `/t/<token>`; every admin path returns `404` there. The tunnel scripts
  only accept the loopback tracking target and validate named-tunnel ingress.
- **No public admin surface**: the tunnel verifies `/healthz` on the public URL;
  admin/database paths (`/`, `/api/*`, `/index.html`, `/app.py`, `/iplink.db`)
  are not reachable through it.
- **Admin hardening**: strict CORS allowlist for the local UI origins (`8765`,
  `8766`), `403` on POSTs from disallowed origins, `64 KiB` request-body limit
  with JSON `413`, JSON `404/405/413` handlers, and security headers
  (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `no-store`).
- **Tracking hardening**: strict CSP (`default-src 'none'`), `Permissions-Policy`
  disabling geolocation/camera/microphone, `X-Robots-Tag: noindex`,
  `no-store`, HSTS on the public HTTPS edge, and per-IP GET/POST rate limiting
  with `429` + `Retry-After`.
- **Token handling**: new tokens are 48 lowercase hex characters (192 bits,
  generated with `secrets.token_hex(24)`); legacy 32-hex tokens remain valid.
  128-bit+ validation rejects malformed tokens. Logs redact `/t/<token>` and
  `?token=<hex>` values, and the HTTP server logger is raised to WARNING to
  avoid access-log leakage.
- **Proxy trust**: the tracking service never blindly trusts
  `X-Forwarded-For`. `CF-Connecting-IP` is only honored when the direct peer is
  the local loopback proxy and the value is a globally routable IP; otherwise the
  direct peer address is used.
- **Consent first**: `GET /t/<token>` shows a tracking notice and records
  nothing. No click is stored unless the visitor opts in to tracking; declining
  redirects/serves a "not recorded" page with no write. Approximate geo
  (coarse country/region/city) is only looked up and stored with a separate
  geo-consent checkbox.
- **Data minimisation**: raw IP addresses and full user-agent strings are never
  persisted; clicks store derived browser and device class, timestamp, consent
  flags and (opt-in) coarse geo only. Click IDs are random UUIDs.
- **Retention and deletion**: retention days are persisted in SQLite (default
  30, max 3650) and expired links/clicks are purged. Links can be deleted
  individually (including their clicks) or all analytics data can be deleted;
  retention `0` clears all data.
- **Private logs**: service logs live under `.run/`, are git-ignored and are
  redacted for tracking tokens. Never expose `.run/`, `.backups/` or the SQLite
  file.

Full backend configuration, endpoint reference and privacy details are in
`..\APIS\API IP link\README.md`. Pre-change backups are kept under `.backups/`
(git-ignored).

## Troubleshooting

| Symptom | Fix |
|---|---|
| UI shows "Public endpoint unavailable" / create returns 503 | Start a tunnel (`.\start_cloudflare_tunnel.ps1`) or set a valid public `https://` `PUBLIC_BASE_URL`; confirm the tracking service is healthy on `127.0.0.1:8008`. |
| "cloudflared was not found" | Run the tunnel script with `-InstallCloudflared` (downloads to `tools\cloudflared\cloudflared.exe`), install via winget, or set `CLOUDFLARED_PATH`. |
| Tunnel start fails or times out | Check `.run/cloudflared.err.log` and `.run/tunnel-state.json`; verify internet/DNS access to Cloudflare; confirm `http://127.0.0.1:8008/healthz` works locally. |
| Tracking service not healthy | Run `.\start_tracking_service.ps1`, then check `.run/tracking.err.log`; ensure port 8008 is free or set `ORBIS_TRACKING_PORT`/`-Port`. |
| Port already in use | `stop_services.ps1` only stops processes it recognises as ORBIS services and leaves unrelated owners untouched; check the reported PID. |
| Link copy disabled | No verified public HTTPS endpoint (tunnel stopped or `PUBLIC_BASE_URL` invalid). Start the tunnel and wait for "Connected · verified". |
| Quick Tunnel URL changed after restart | Expected for Quick Tunnels; the admin API switches links to the new verified URL automatically. Use a Named Tunnel for a stable hostname. |

---

# Discord Lookup API

FastAPI application with public Discord user and server lookups integrated into the existing API.

## Run

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
# Add your own bot token to .env, then:
python -m uvicorn app.main:app --reload --port 8006
```

Interactive OpenAPI documentation is available at `http://127.0.0.1:8006/docs`.

## Configuration

Copy `.env.example` to `.env`. Never commit `.env` or expose its token in responses/logs.

| Variable | Default | Purpose |
|---|---:|---|
| `DISCORD_TOKEN` | unset | Bot token required for user lookups and optional for enriching server lookups. Unauthenticated widget/invite sources may work without it; guild preview may require authentication. |
| `DISCORD_CACHE_TTL_SECONDS` | `300` | Lifetime of cached user/server responses. |
| `DISCORD_CACHE_MAX_ENTRIES` | `1024` | Maximum in-memory cache entries; oldest entries are evicted first. |
| `DISCORD_REQUEST_MIN_INTERVAL_SECONDS` | `0.25` | Minimum interval between outbound Discord request starts. |
| `DISCORD_REQUEST_TIMEOUT_SECONDS` | `10` | Timeout for each Discord request. |
| `DISCORD_MAX_RETRIES` | `2` | Retries for rate limits, timeouts, and network errors. |

The module caches successful responses in process memory. A cached response has `"mode": "cache"`; a fresh request has `"mode": "live"`. Discord `429` responses are retried using their `retry_after` value.

## `GET /api/discord/user/{id}`

Retrieves the public user object from the official Discord REST API using the configured bot token. The bot does not need to join a server for this lookup, but Discord ultimately controls which user IDs and fields it returns.

### Parameters

- `id` (path, required): Discord user snowflake, 17–20 digits and within unsigned 64-bit range.

### Example

```http
GET /api/discord/user/1577662231062126734
```

```json
{
  "user": {
    "id": "1577662231062126734",
    "username": "GameScout Bot",
    "display_name": "GameScout Bot",
    "discriminator": "8429",
    "bot": true,
    "avatar_hash": null,
    "avatar_url": null,
    "banner_hash": null,
    "banner_url": null,
    "accent_color": null,
    "accent_color_hex": null,
    "public_flags": 0,
    "badges": [],
    "created_at": "2026-12-02T12:26:27.432000Z",
    "profile_url": "https://discord.com/users/1577662231062126734"
  },
  "source": "Discord REST v10 /users/{user_id}",
  "limitations": [
    "Only fields returned by Discord's public user object are included.",
    "Profile bio, friends, relationships, and private connections are not available through this endpoint."
  ],
  "mode": "live"
}
```

Avatar/banner values are `null` when Discord does not provide them. `created_at` is derived from the user snowflake. `public_flags` is Discord's original bitfield; `badges` is a best-effort decoded list and may not include future badge types.

## `GET /api/discord/server/{id}`

Retrieves server information without joining the server. The module tries these official sources:

1. `GET /guilds/{id}?with_counts=true` when the configured bot is already a member.
2. `GET /guilds/{id}/preview` for a publicly available/lurkable server preview.
3. `GET /guilds/{id}/widget.json` when the server has enabled its public widget.

A known invite can optionally be resolved with `GET /invites/{code}`; its guild ID must match the requested server. The invite's public guild object and counts are also used as a fallback when preview/widget data is unavailable.

### Parameters

- `id` (path, required): Discord server snowflake, 17–20 digits and within unsigned 64-bit range.
- `invite` (query, optional): Invite **code**, not a full URL. Example: `discord-developers`.

### Examples

```http
GET /api/discord/server/613425648685547541
GET /api/discord/server/613425648685547541?invite=discord-developers
```

```json
{
  "server": {
    "id": "613425648685547541",
    "name": "Discord Developers",
    "description": "Example server description",
    "icon_hash": "example_hash",
    "icon_url": "https://cdn.discordapp.com/icons/613425648685547541/example_hash.png?size=1024",
    "banner_hash": null,
    "banner_url": null,
    "created_at": "2019-08-20T17:34:31.544000Z",
    "features": [],
    "member_statistics": {
      "approximate_member_count": 314673,
      "approximate_presence_count": 80549
    }
  },
  "invite": {
    "code": "discord-developers",
    "url": "https://discord.gg/discord-developers",
    "channel_id": "613430047285706767",
    "channel_name": "rules",
    "approximate_member_count": 314674,
    "approximate_presence_count": 80549,
    "expires_at": null
  },
  "sources": [
    "Discord REST v10 /guilds/{guild_id}/preview"
  ],
  "limitations": [
    "Public preview fields are limited by Discord."
  ],
  "mode": "live"
}
```

Member statistics are approximate and availability depends on the source. Descriptions, icons, banners, invites, and counts can be `null` or absent when Discord does not expose them. If neither bot access, public preview, nor widget data is available, the endpoint returns `404` explaining that the server was not found or public lookup is disabled. The module never sends a request to join a server.

## Errors and logging

Errors use the existing FastAPI JSON format:

```json
{"detail": "user id must be a valid Discord snowflake (17-20 digits)"}
```

Common statuses are `400` (invite/server mismatch), `403` (restricted resource), `404` (not found or no public server data), `422` (invalid ID/invite), `429` (Discord rate limit), `502` (upstream/network failure), `503` (missing or invalid bot token), and `504` (upstream timeout). Network and upstream failures are logged through the application's normal Uvicorn/Python logging; credentials are never logged.

## Tests

```powershell
python -m pytest -q
```

Tests cover response normalization, badge decoding, both routes, invalid inputs, error format, caching, snowflake validation, and the existing health route. Live smoke tests were also run against Discord's official API for the configured bot, its existing guild, and the public Discord Developers preview without joining that guild.
