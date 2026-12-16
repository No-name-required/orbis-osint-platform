"""Public Discord user and server lookups for the existing FastAPI app.

Only official Discord REST endpoints and CDN URLs are used. Server lookup tries,
in order, a guild the bot can already access, Discord's public guild preview,
and Discord's public widget. It never joins a guild or uses a user token.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

import aiohttp
from fastapi import APIRouter, HTTPException, Query

logger = logging.getLogger(__name__)

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_CDN = "https://cdn.discordapp.com"
DISCORD_EPOCH_MS = 1420070400000
SNOWFLAKE_RE = re.compile(r"^[0-9]{17,20}$")
INVITE_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
MAX_SNOWFLAKE = (1 << 64) - 1

BADGES = {
    1 << 0: ("staff", "Discord Staff"),
    1 << 1: ("partner", "Partnered Server Owner"),
    1 << 2: ("hypesquad_events", "HypeSquad Events"),
    1 << 3: ("bug_hunter_level_1", "Bug Hunter Level 1"),
    1 << 6: ("hypesquad_bravery", "HypeSquad Bravery"),
    1 << 7: ("hypesquad_brilliance", "HypeSquad Brilliance"),
    1 << 8: ("hypesquad_balance", "HypeSquad Balance"),
    1 << 9: ("early_supporter", "Early Supporter"),
    1 << 14: ("bug_hunter_level_2", "Bug Hunter Level 2"),
    1 << 16: ("verified_bot", "Verified Bot"),
    1 << 17: ("early_verified_bot_developer", "Early Verified Bot Developer"),
    1 << 18: ("discord_certified_moderator", "Discord Certified Moderator"),
    1 << 23: ("active_developer", "Active Developer"),
}


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def validate_snowflake(value: str, label: str = "id") -> str:
    """Validate an unsigned 64-bit Discord snowflake in its normal string form."""
    text = str(value or "").strip()
    if not SNOWFLAKE_RE.fullmatch(text) or int(text) > MAX_SNOWFLAKE:
        raise HTTPException(422, f"{label} must be a valid Discord snowflake (17-20 digits)")
    return text


def snowflake_created_at(value: str) -> str:
    milliseconds = (int(value) >> 22) + DISCORD_EPOCH_MS
    return datetime.fromtimestamp(milliseconds / 1000, tz=timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def cdn_url(kind: str, owner_id: str, asset_hash: str | None, size: int = 1024) -> str | None:
    if not asset_hash:
        return None
    extension = "gif" if asset_hash.startswith("a_") else "png"
    return f"{DISCORD_CDN}/{kind}/{owner_id}/{asset_hash}.{extension}?size={size}"


def public_badges(flags: int) -> list[dict[str, Any]]:
    return [
        {"bit": bit, "code": code, "name": name}
        for bit, (code, name) in BADGES.items()
        if flags & bit
    ]


def normalise_public_user(raw: Mapping[str, Any]) -> dict[str, Any]:
    user_id = str(raw["id"])
    username = str(raw.get("username") or "")
    display_name = raw.get("global_name") or username
    flags = int(raw.get("public_flags") or 0)
    accent_color = raw.get("accent_color")
    return {
        "id": user_id,
        "username": username,
        "display_name": display_name,
        "discriminator": raw.get("discriminator") or "0",
        "bot": bool(raw.get("bot", False)),
        "avatar_hash": raw.get("avatar"),
        "avatar_url": cdn_url("avatars", user_id, raw.get("avatar")),
        "banner_hash": raw.get("banner"),
        "banner_url": cdn_url("banners", user_id, raw.get("banner")),
        "accent_color": accent_color,
        "accent_color_hex": f"#{accent_color:06X}" if isinstance(accent_color, int) else None,
        "public_flags": flags,
        "badges": public_badges(flags),
        "created_at": snowflake_created_at(user_id),
        "profile_url": f"https://discord.com/users/{user_id}",
    }


class TTLCache:
    """Small, bounded in-memory TTL cache; values are treated as immutable."""

    def __init__(self, ttl_seconds: float, max_entries: int) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._values: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> tuple[bool, Any]:
        item = self._values.get(key)
        if item is None:
            return False, None
        expires_at, value = item
        if expires_at <= time.monotonic():
            self._values.pop(key, None)
            return False, None
        return True, value

    def set(self, key: str, value: Any) -> None:
        if len(self._values) >= self.max_entries:
            oldest = min(self._values, key=lambda item: self._values[item][0])
            self._values.pop(oldest, None)
        self._values[key] = (time.monotonic() + self.ttl_seconds, value)


class OutboundRateLimiter:
    """Serialize Discord requests with a configurable minimum start interval."""

    def __init__(self, min_interval: float) -> None:
        self.min_interval = min_interval
        self._next_start = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            delay = max(0.0, self._next_start - now)
            self._next_start = max(now, self._next_start) + self.min_interval
        if delay:
            await asyncio.sleep(delay)


@dataclass
class DiscordResponse:
    status: int
    body: Any
    headers: Mapping[str, str]


class DiscordOSINTClient:
    def __init__(self) -> None:
        self.timeout_seconds = _env_float("DISCORD_REQUEST_TIMEOUT_SECONDS", 10.0, 0.1)
        self.cache = TTLCache(
            _env_float("DISCORD_CACHE_TTL_SECONDS", 300.0),
            _env_int("DISCORD_CACHE_MAX_ENTRIES", 1024),
        )
        self.limiter = OutboundRateLimiter(
            _env_float("DISCORD_REQUEST_MIN_INTERVAL_SECONDS", 0.25)
        )
        self.max_retries = _env_int("DISCORD_MAX_RETRIES", 2, 0)
        self._session: aiohttp.ClientSession | None = None

    @staticmethod
    def token() -> str:
        return (os.environ.get("DISCORD_TOKEN") or "").strip()

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                headers={"Accept": "application/json", "User-Agent": "ORBIS-Discord-OSINT/1.0"},
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def request(self, path: str, *, authenticated: bool) -> DiscordResponse:
        headers = {}
        if authenticated:
            if not self.token():
                raise HTTPException(503, "DISCORD_TOKEN is required for Discord user lookups")
            headers["Authorization"] = f"Bot {self.token()}"

        for attempt in range(self.max_retries + 1):
            await self.limiter.wait()
            try:
                session = await self.session()
                async with session.get(DISCORD_API_BASE + path, headers=headers) as response:
                    try:
                        body = await response.json(content_type=None)
                    except (aiohttp.ContentTypeError, ValueError):
                        body = await response.text()
                    if response.status == 429 and attempt < self.max_retries:
                        retry_after = 1.0
                        if isinstance(body, dict):
                            try:
                                retry_after = float(body.get("retry_after", 1.0))
                            except (TypeError, ValueError):
                                pass
                        logger.warning("Discord rate limit on %s; retrying in %.2fs", path, retry_after)
                        await asyncio.sleep(max(0.0, retry_after))
                        continue
                    return DiscordResponse(response.status, body, response.headers)
            except asyncio.TimeoutError as exc:
                if attempt < self.max_retries:
                    continue
                raise HTTPException(504, "Discord API request timed out") from exc
            except aiohttp.ClientError as exc:
                if attempt < self.max_retries:
                    continue
                logger.warning("Discord network error on %s: %s", path, exc)
                raise HTTPException(502, "Discord API network error") from exc

        raise HTTPException(502, "Discord API request failed")

    @staticmethod
    def error_message(response: DiscordResponse) -> str:
        if isinstance(response.body, dict):
            return str(response.body.get("message") or response.body.get("code") or response.body)
        return str(response.body or "unknown error")

    async def user(self, user_id: str) -> dict[str, Any]:
        cache_key = f"user:{user_id}"
        hit, cached = self.cache.get(cache_key)
        if hit:
            return {**cached, "mode": "cache"}

        response = await self.request(f"/users/{user_id}", authenticated=True)
        if response.status == 404:
            raise HTTPException(404, f"Discord user {user_id} was not found")
        if response.status == 401:
            raise HTTPException(503, "Discord bot token is invalid or expired")
        if response.status == 403:
            raise HTTPException(403, "Discord does not allow this bot to retrieve the user")
        if response.status == 429:
            raise HTTPException(429, "Discord user lookup is rate limited; retry later")
        if response.status != 200 or not isinstance(response.body, dict):
            logger.warning("Discord user lookup %s failed: HTTP %s", user_id, response.status)
            raise HTTPException(502, f"Discord user lookup failed: HTTP {response.status}")

        result = {
            "user": normalise_public_user(response.body),
            "source": "Discord REST v10 /users/{user_id}",
            "limitations": [
                "Only fields returned by Discord's public user object are included.",
                "Profile bio, friends, relationships, and private connections are not available through this endpoint.",
            ],
            "mode": "live",
        }
        self.cache.set(cache_key, result)
        return result

    async def _invite(
        self, code: str, guild_id: str
    ) -> tuple[dict[str, Any] | None, str | None, dict[str, Any]]:
        response = await self.request(
            f"/invites/{code}?with_counts=true&with_expiration=true", authenticated=False
        )
        if response.status == 429:
            raise HTTPException(429, "Discord invite lookup is rate limited; retry later")
        if response.status != 200 or not isinstance(response.body, dict):
            return None, f"Invite information unavailable: HTTP {response.status}.", {}
        invite_guild = response.body.get("guild") or {}
        if str(invite_guild.get("id")) != guild_id:
            raise HTTPException(400, "The invite belongs to a different server")
        channel = response.body.get("channel") or {}
        return {
            "code": response.body.get("code") or code,
            "url": f"https://discord.gg/{response.body.get('code') or code}",
            "channel_id": channel.get("id"),
            "channel_name": channel.get("name"),
            "approximate_member_count": response.body.get("approximate_member_count"),
            "approximate_presence_count": response.body.get("approximate_presence_count"),
            "expires_at": response.body.get("expires_at"),
        }, None, response.body

    async def server(self, guild_id: str, invite_code: str | None = None) -> dict[str, Any]:
        cache_key = f"server:{guild_id}:invite:{invite_code or ''}"
        hit, cached = self.cache.get(cache_key)
        if hit:
            return {**cached, "mode": "cache"}

        raw: dict[str, Any] = {}
        widget: dict[str, Any] = {}
        sources: list[str] = []
        limitations: list[str] = []
        attempted: list[str] = []
        statuses: list[int] = []

        if self.token():
            attempted.append("bot_guild")
            response = await self.request(
                f"/guilds/{guild_id}?with_counts=true", authenticated=True
            )
            statuses.append(response.status)
            if response.status == 200 and isinstance(response.body, dict):
                raw = response.body
                sources.append("Discord REST v10 /guilds/{guild_id}?with_counts=true")
            elif response.status == 401:
                raise HTTPException(503, "Discord bot token is invalid or expired")
            elif response.status not in (403, 404):
                logger.warning("Discord guild lookup %s failed: HTTP %s", guild_id, response.status)

        if not raw:
            attempted.append("public_preview")
            response = await self.request(
                f"/guilds/{guild_id}/preview", authenticated=bool(self.token())
            )
            statuses.append(response.status)
            if response.status == 200 and isinstance(response.body, dict):
                raw = response.body
                sources.append("Discord REST v10 /guilds/{guild_id}/preview")
                limitations.append("Public preview fields are limited by Discord.")

        # The widget is public, does not require guild membership, and may expose
        # an invite plus an online-presence count when the server enables it.
        attempted.append("public_widget")
        widget_response = await self.request(f"/guilds/{guild_id}/widget.json", authenticated=False)
        statuses.append(widget_response.status)
        if widget_response.status == 200 and isinstance(widget_response.body, dict):
            widget = widget_response.body
            sources.append("Discord REST v10 /guilds/{guild_id}/widget.json")
            if not raw:
                raw = widget
                limitations.append(
                    "Only the public widget is enabled; description, icon, banner, and total member count may be unavailable."
                )

        # A known invite is itself an official public source and can provide a
        # guild object even when preview requires authentication and the widget
        # is disabled. Widget invites are enriched through the same endpoint.
        invite: dict[str, Any] | None = None
        selected_invite = invite_code
        widget_invite = widget.get("instant_invite")
        if not selected_invite and widget_invite:
            selected_invite = str(widget_invite).rstrip("/").split("/")[-1]
        if selected_invite:
            invite, invite_error, invite_raw = await self._invite(selected_invite, guild_id)
            if invite_error:
                limitations.append(invite_error)
            invite_guild = invite_raw.get("guild") or {}
            if invite_guild:
                sources.append("Discord REST v10 /invites/{invite_code}")
                if not raw:
                    limitations.append("Server fields were derived from a public invite.")
                raw = {**invite_guild, **raw}

        if not raw:
            logger.info("No accessible Discord guild data for %s via %s", guild_id, attempted)
            if 429 in statuses:
                raise HTTPException(429, "Discord server lookup is rate limited; retry later")
            if any(status >= 500 for status in statuses):
                raise HTTPException(502, "Discord server lookup failed upstream")
            raise HTTPException(
                404,
                "Server was not found or no public data is available. A bot token, public preview/widget, "
                "bot membership, or a valid ?invite=CODE may be required",
            )

        member_count = (
            raw.get("approximate_member_count")
            or raw.get("member_count")
            or (invite or {}).get("approximate_member_count")
        )
        presence_count = (
            raw.get("approximate_presence_count")
            or raw.get("presence_count")
            or widget.get("presence_count")
            or (invite or {}).get("approximate_presence_count")
        )
        server = {
            "id": guild_id,
            "name": raw.get("name") or widget.get("name"),
            "description": raw.get("description"),
            "icon_hash": raw.get("icon"),
            "icon_url": cdn_url("icons", guild_id, raw.get("icon")),
            "banner_hash": raw.get("banner"),
            "banner_url": cdn_url("banners", guild_id, raw.get("banner")),
            "created_at": snowflake_created_at(guild_id),
            "features": raw.get("features") or [],
            "member_statistics": {
                "approximate_member_count": member_count,
                "approximate_presence_count": presence_count,
            },
        }

        if invite is None:
            limitations.append(
                "No public invite information was available; pass ?invite=CODE to look up a known invite."
            )

        result = {
            "server": server,
            "invite": invite,
            "sources": sources,
            "limitations": limitations,
            "mode": "live",
        }
        self.cache.set(cache_key, result)
        return result


client = DiscordOSINTClient()
router = APIRouter(prefix="/api/discord", tags=["discord-osint"])


@router.get("/user/{id}")
async def discord_user_lookup(id: str) -> dict[str, Any]:
    return await client.user(validate_snowflake(id, "user id"))


@router.get("/server/{id}")
async def discord_server_lookup(
    id: str,
    invite: str | None = Query(default=None, min_length=1, max_length=64),
) -> dict[str, Any]:
    guild_id = validate_snowflake(id, "server id")
    if invite is not None and not INVITE_RE.fullmatch(invite):
        raise HTTPException(422, "invite must be a Discord invite code, not a URL")
    return await client.server(guild_id, invite)


async def close_discord_osint() -> None:
    await client.close()
