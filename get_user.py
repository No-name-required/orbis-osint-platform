#!/usr/bin/env python3
"""
Asynchronously fetch a Discord user object by ID.

Endpoint: GET https://discord.com/api/v10/users/{user_id}

Usage:
    python get_user.py <user_id> [--token <token>] [--no-bot]

The token is read from --token, then the DISCORD_TOKEN environment variable,
then the DISCORD_TOKEN entry in the .env file beside this script (loaded by
python-dotenv), so it never has to live in the source file.

Note: Discord's API expects a BOT token ("Authorization: Bot <token>").
User-account tokens used to automate an account ("self-bots") violate the
Discord Terms of Service and can get the account terminated.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

import aiohttp
from dotenv import load_dotenv

# Load DISCORD_TOKEN (and any other variables) from the .env file next to
# this script. Existing environment variables are not overwritten.
load_dotenv()

API_BASE = "https://discord.com/api/v10"
USER_AGENT = "DiscordUserFetcher/1.0 (https://github.com/example, 1.0)"
TIMEOUT_SECONDS = 10


class DiscordAPIError(Exception):
    """Raised when the API answers with a non-200 status code."""

    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self.body = body
        super().__init__(f"Discord API returned HTTP {status}: {body!r}")


def build_headers(token: str, *, bot: bool) -> dict[str, str]:
    """Return the request headers. Bot tokens need the 'Bot ' prefix."""
    authorization = f"Bot {token}" if bot else token
    return {
        "Authorization": authorization,
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }


async def get_user(
    session: aiohttp.ClientSession,
    user_id: str,
    token: str,
    *,
    bot: bool = True,
) -> dict[str, Any]:
    """GET /users/{user_id} and return the decoded JSON body.

    Raises DiscordAPIError for any status other than 200 and lets
    aiohttp.ClientError / asyncio.TimeoutError bubble up to the caller.
    """
    url = f"{API_BASE}/users/{user_id}"
    headers = build_headers(token, bot=bot)

    async with session.get(url, headers=headers) as response:
        # Discord answers 429 with a retry_after value in the body.
        if response.status == 429:
            body = await safe_json(response)
            retry_after = 0.0
            if isinstance(body, dict):
                retry_after = float(body.get("retry_after", 1.0))
            print(f"Rate limited. Retry after {retry_after:.2f}s.", file=sys.stderr)
            raise DiscordAPIError(response.status, body)

        if response.status != 200:
            body = await safe_json(response)
            hints = {
                401: "Invalid or expired token.",
                403: "The token is not allowed to access this resource.",
                404: "No user exists with that ID.",
            }
            hint = hints.get(response.status)
            if hint:
                print(hint, file=sys.stderr)
            raise DiscordAPIError(response.status, body)

        return await response.json(content_type=None)


async def safe_json(response: aiohttp.ClientResponse) -> Any:
    """Decode a response body as JSON, falling back to text."""
    try:
        return await response.json(content_type=None)
    except (aiohttp.ContentTypeError, json.JSONDecodeError, ValueError):
        return await response.text()


async def run(user_id: str, token: str, *, bot: bool) -> int:
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            user = await get_user(session, user_id, token, bot=bot)
    except DiscordAPIError as exc:
        print(f"Request failed: {exc}", file=sys.stderr)
        return 1
    except asyncio.TimeoutError:
        print(f"Request timed out after {TIMEOUT_SECONDS}s.", file=sys.stderr)
        return 1
    except aiohttp.ClientError as exc:
        print(f"Network error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(user, indent=2, ensure_ascii=False))
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fetch a Discord user by ID.")
    parser.add_argument("user_id", help="Discord user ID (snowflake).")
    parser.add_argument(
        "--token",
        default=os.environ.get("DISCORD_TOKEN"),
        help="Authorization token. Defaults to the DISCORD_TOKEN env var.",
    )
    parser.add_argument(
        "--no-bot",
        dest="bot",
        action="store_false",
        help="Send the token without the 'Bot ' prefix.",
    )
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args()
    if not args.token:
        print(
            "No token provided. Pass --token, set DISCORD_TOKEN, or add "
            "DISCORD_TOKEN to .env.",
            file=sys.stderr,
        )
        return 2
    if not args.user_id.isdigit():
        print("User ID must be a numeric snowflake.", file=sys.stderr)
        return 2
    return asyncio.run(run(args.user_id, args.token, bot=args.bot))


if __name__ == "__main__":
    raise SystemExit(main())
