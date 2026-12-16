"""Discord lookup API.

Wraps the two real clients in this folder:

* ``get_user.py``    -> ``GET https://discord.com/api/v10/users/{user_id}``
* ``membership.py``  -> ``GET https://discord.com/api/v10/guilds/{guild_id}/members/{user_id}``

The bot token is loaded server-side from ``.env`` and is never returned to the
browser.  Membership checks use the source client's per-guild rate limiter and
retry handling.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .discord_osint import close_discord_osint, router as discord_osint_router

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

load_dotenv(ROOT / ".env")

from get_user import DiscordAPIError, get_user as discord_get_user  # noqa: E402
from membership import check_memberships  # noqa: E402

API_BASE = "https://discord.com/api/v10"
USER_AGENT = "ORBIS-Discord-API/1.0"
DISCORD_EPOCH_MS = 1420070400000
DEFAULT_TIMEOUT = 20.0
DEFAULT_MIN_INTERVAL = 5.0
DISCORD_CDN = "https://cdn.discordapp.com"

DISCLAIMER = (
    "Discord user data is fetched live through the local bot token. Guild "
    "membership results are only available for guilds the bot can see; "
    "forbidden or unknown guilds are reported as such and are never treated "
    "as proof of non-membership. Respect Discord's terms and rate limits."
)


def _token() -> str:
    return (os.environ.get("DISCORD_TOKEN") or "").strip()


def _snowflake_time(value: str) -> str | None:
    try:
        ms = (int(value) >> 22) + DISCORD_EPOCH_MS
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _avatar_url(user_id: str, avatar: str | None, size: int = 128) -> str | None:
    if not avatar:
        return None
    ext = "gif" if str(avatar).startswith("a_") else "png"
    return f"{DISCORD_CDN}/avatars/{user_id}/{avatar}.{ext}?size={size}"


def _guild_icon_url(guild_id: str, icon: str | None, size: int = 128) -> str | None:
    if not icon:
        return None
    ext = "gif" if str(icon).startswith("a_") else "png"
    return f"{DISCORD_CDN}/icons/{guild_id}/{icon}.{ext}?size={size}"


def normalise_user(user: dict[str, Any]) -> dict[str, Any]:
    user_id = str(user.get("id") or "")
    username = user.get("username") or ""
    global_name = user.get("global_name") or None
    return {
        "id": user_id,
        "username": username,
        "global_name": global_name,
        "display_name": global_name or username,
        "discriminator": user.get("discriminator") or "0",
        "bot": bool(user.get("bot", False)),
        "system": bool(user.get("system", False)),
        "avatar": user.get("avatar"),
        "avatar_url": _avatar_url(user_id, user.get("avatar")),
        "banner": user.get("banner"),
        "accent_color": user.get("accent_color"),
        "public_flags": user.get("public_flags"),
        "created_at": _snowflake_time(user_id),
        "profile_url": f"https://discord.com/users/{user_id}" if user_id else None,
    }


def normalise_guild(guild: dict[str, Any]) -> dict[str, Any]:
    guild_id = str(guild.get("id") or "")
    return {
        "id": guild_id,
        "name": guild.get("name") or guild_id,
        "icon": guild.get("icon"),
        "icon_url": _guild_icon_url(guild_id, guild.get("icon")),
        "owner": bool(guild.get("owner", False)),
        "permissions": guild.get("permissions"),
        "features": guild.get("features") or [],
        "created_at": _snowflake_time(guild_id),
    }


class LookupRequest(BaseModel):
    user_id: str = Field(..., description="Numeric Discord user snowflake")
    guild_ids: list[str] = Field(default_factory=list, description="Guild IDs to check membership for")
    min_interval: float = Field(DEFAULT_MIN_INTERVAL, ge=0, le=30)


class UserRequest(BaseModel):
    user_id: str


class MembershipRequest(BaseModel):
    user_id: str
    guild_ids: list[str] = Field(default_factory=list)
    min_interval: float = Field(DEFAULT_MIN_INTERVAL, ge=0, le=30)


def _require_token() -> str:
    token = _token()
    if not token:
        raise HTTPException(503, "DISCORD_TOKEN is not configured in the API discord .env file")
    return token


def _check_snowflake(value: str, label: str) -> str:
    text = str(value or "").strip()
    if not text.isdigit() or len(text) < 5:
        raise HTTPException(422, f"{label} must be a numeric Discord snowflake")
    return text


async def _discord_get(path: str) -> Any:
    token = _require_token()
    headers = {
        "Authorization": f"Bot {token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(API_BASE + path, headers=headers) as response:
                status = response.status
                try:
                    body = await response.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    body = await response.text()
                if status == 429:
                    retry = 1.0
                    if isinstance(body, dict):
                        try:
                            retry = float(body.get("retry_after", 1.0))
                        except (TypeError, ValueError):
                            pass
                    raise HTTPException(429, f"Discord rate limit; retry after {retry:.2f}s")
                if status == 401:
                    raise HTTPException(503, "Discord token is invalid or expired")
                if status == 403:
                    raise HTTPException(503, "Discord token is not allowed to access this resource")
                if status != 200:
                    message = body.get("message") if isinstance(body, dict) else body
                    raise HTTPException(502, f"Discord API returned HTTP {status}: {message}")
                return body
    except HTTPException:
        raise
    except asyncio.TimeoutError as exc:
        raise HTTPException(504, f"Discord API timed out after {DEFAULT_TIMEOUT:.0f}s") from exc
    except aiohttp.ClientError as exc:
        raise HTTPException(502, f"Discord API network error: {exc}") from exc


async def _fetch_user(user_id: str) -> dict[str, Any]:
    token = _require_token()
    timeout = aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            raw = await discord_get_user(session, user_id, token, bot=True)
        return normalise_user(raw)
    except DiscordAPIError as exc:
        if exc.status == 404:
            raise HTTPException(404, f"Discord user {user_id} was not found") from exc
        if exc.status == 401:
            raise HTTPException(503, "Discord token is invalid or expired") from exc
        if exc.status == 403:
            raise HTTPException(503, "Discord token is not allowed to read users") from exc
        if exc.status == 429:
            raise HTTPException(429, "Discord rate limit while fetching user") from exc
        raise HTTPException(502, f"Discord API returned HTTP {exc.status}") from exc
    except asyncio.TimeoutError as exc:
        raise HTTPException(504, f"Discord user lookup timed out after {DEFAULT_TIMEOUT:.0f}s") from exc
    except aiohttp.ClientError as exc:
        raise HTTPException(502, f"Discord API network error: {exc}") from exc


# --------------------------------------------------------------------------- #
# Token probe and cache
# --------------------------------------------------------------------------- #
_probe_lock = threading.Lock()
_probe_state: dict[str, Any] = {
    "checked": False,
    "valid": None,
    "bot": None,
    "error": None,
    "checked_at": None,
}
_guild_cache: dict[str, Any] = {"at": 0.0, "data": None}


async def _probe_token() -> None:
    try:
        raw = await _discord_get("/users/@me")
        bot = normalise_user(raw)
        with _probe_lock:
            _probe_state.update(
                checked=True,
                valid=True,
                bot=bot,
                error=None,
                checked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            )
    except HTTPException as exc:
        with _probe_lock:
            _probe_state.update(
                checked=True,
                valid=False,
                bot=None,
                error=str(exc.detail),
                checked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            )
    except Exception as exc:  # noqa: BLE001 - probe must never crash startup
        with _probe_lock:
            _probe_state.update(
                checked=True,
                valid=False,
                bot=None,
                error=f"{type(exc).__name__}: {exc}",
                checked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            )


def _probe_snapshot() -> dict[str, Any]:
    with _probe_lock:
        return dict(_probe_state)


async def _bot_guilds(force: bool = False) -> list[dict[str, Any]]:
    now = time.monotonic()
    cached = _guild_cache.get("data")
    if not force and cached is not None and now - float(_guild_cache.get("at") or 0) < 60:
        return cached
    raw = await _discord_get("/users/@me/guilds")
    guilds = [normalise_guild(g) for g in raw if isinstance(g, dict)]
    _guild_cache["at"] = now
    _guild_cache["data"] = guilds
    return guilds


@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ARG001
    if _token():
        asyncio.create_task(_probe_token())
    try:
        yield
    finally:
        await close_discord_osint()


app = FastAPI(
    title="Discord Lookup API",
    version=__version__,
    description="Local wrapper around the real Discord REST clients in this folder.",
    lifespan=lifespan,
)
app.include_router(discord_osint_router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def root() -> dict[str, Any]:
    return {
        "service": "Discord Lookup API",
        "version": __version__,
        "docs": "/docs",
        "endpoints": [
            "/api/health",
            "/api/v1/guilds",
            "/api/v1/user",
            "/api/v1/memberships",
            "/api/v1/lookup",
            "/api/discord/user/{id}",
            "/api/discord/server/{id}",
        ],
        "token_configured": bool(_token()),
        "disclaimer": DISCLAIMER,
    }


@app.get("/api/health")
def health() -> JSONResponse:
    probe = _probe_snapshot()
    configured = bool(_token())
    if not configured:
        status = "degraded"
    elif probe.get("checked") and not probe.get("valid"):
        status = "degraded"
    else:
        status = "ok"
    return JSONResponse(
        {
            "status": status,
            "version": __version__,
            "token": {
                "configured": configured,
                "valid": probe.get("valid"),
                "checked": probe.get("checked"),
                "error": probe.get("error"),
                "checked_at": probe.get("checked_at"),
            },
            "bot": probe.get("bot"),
            "disclaimer": DISCLAIMER,
        }
    )


@app.get("/api/v1/guilds")
async def guilds(refresh: bool = False) -> dict[str, Any]:
    data = await _bot_guilds(force=refresh)
    return {"guilds": data, "count": len(data)}


@app.post("/api/v1/user")
async def user_lookup(payload: UserRequest) -> dict[str, Any]:
    user_id = _check_snowflake(payload.user_id, "user_id")
    user = await _fetch_user(user_id)
    return {"user": user, "mode": "live", "source": "Discord REST v10 /users/{user_id}"}


async def _membership_dicts(
    user_id: str, guild_ids: list[str], min_interval: float
) -> list[dict[str, Any]]:
    clean = [_check_snowflake(g, "guild_id") for g in guild_ids]
    if not clean:
        return []
    token = _require_token()
    try:
        results = await check_memberships(
            user_id,
            clean,
            token=token,
            min_interval=min_interval,
            timeout=DEFAULT_TIMEOUT,
            max_concurrency=4,
            max_retries=2,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    out: list[dict[str, Any]] = []
    for result in results:
        member = result.member if isinstance(result.member, dict) else None
        out.append(
            {
                "guild_id": result.guild_id,
                "status": result.status,
                "is_member": result.is_member,
                "status_code": result.status_code,
                "detail": result.detail,
                "elapsed_ms": int(round(float(result.elapsed) * 1000)),
                "member": member,
                "joined_at": member.get("joined_at") if member else None,
                "roles": member.get("roles") if member else None,
            }
        )
    return out


@app.post("/api/v1/memberships")
async def membership_lookup(payload: MembershipRequest) -> dict[str, Any]:
    user_id = _check_snowflake(payload.user_id, "user_id")
    results = await _membership_dicts(user_id, payload.guild_ids, payload.min_interval)
    return {"user_id": user_id, "results": results, "count": len(results), "mode": "live"}


@app.post("/api/v1/lookup")
async def combined_lookup(payload: LookupRequest) -> dict[str, Any]:
    user_id = _check_snowflake(payload.user_id, "user_id")
    user_task = asyncio.create_task(_fetch_user(user_id))
    membership_task = asyncio.create_task(
        _membership_dicts(user_id, payload.guild_ids, payload.min_interval)
    )
    try:
        user, memberships = await asyncio.gather(user_task, membership_task)
    except Exception:
        for task in (user_task, membership_task):
            if not task.done():
                task.cancel()
        raise
    return {
        "user": user,
        "memberships": memberships,
        "mode": "live",
        "source": "Discord REST v10",
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "disclaimer": DISCLAIMER,
    }


@app.get("/api/v1/samples")
def samples() -> dict[str, Any]:
    """Expose the bot identity as a safe, known lookup example when available."""
    probe = _probe_snapshot()
    items: list[dict[str, Any]] = []
    if probe.get("valid") and isinstance(probe.get("bot"), dict):
        bot = probe["bot"]
        items.append(
            {
                "id": bot.get("id"),
                "name": f"{bot.get('username', 'Bot')} (this bot)",
                "kind": "bot",
            }
        )
    return {"samples": items}
