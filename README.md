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
