#!/usr/bin/env python3
"""
Check whether a Discord user is a member of a list of guilds.

Endpoint used: GET https://discord.com/api/v10/guilds/{guild_id}/members/{user_id}
  * 200 -> the user is a member (body is the guild member object)
  * 404, code 10013 (Unknown Member) -> the user is not a member
  * 404, code 10004 (Unknown Guild)  -> the guild does not exist
  * 403 -> the bot cannot see that guild (not in it, or the privileged
           GUILD_MEMBERS intent is disabled in the Developer Portal)

Rate limiting
-------------
Each guild gets a strict minimum spacing between requests: after a request
to a guild completes, the next request to that same guild cannot start until
at least `min_interval` seconds later (default 5.0). This is enforced per
guild with an asyncio lock, so concurrent callers and retries all respect it.
Discord's 429 responses (`retry_after`, `Retry-After`, `X-RateLimit-Reset-After`
and global rate limits) push the per-guild / global clock even further out.

CLI:
    python membership.py <user_id> <guild_id> [<guild_id> ...] [--min-interval 5]
    python membership.py <user_id> <guild_id> [...] --weights weights.json \
        --json hit-map.json --csv hit-map.csv

Weights JSON maps guild IDs to non-negative importance scores, for example
{"1577064533493678191": 5.0, "123456789012345678": 0.5}. Unlisted guilds use
--default-weight (1.0). JSON and CSV outputs group hits, misses, and unknown
results and include weighted summary totals.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterable, Literal, Mapping, Sequence

import aiohttp
from dotenv import load_dotenv

load_dotenv()

API_BASE = "https://discord.com/api/v10"
USER_AGENT = "DiscordMembershipChecker/1.0 (https://github.com/example, 1.0)"
DEFAULT_MIN_INTERVAL = 5.0
DEFAULT_TIMEOUT = 10.0
DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_MAX_RETRIES = 3

Status = Literal[
    "member",
    "not_member",
    "unknown_guild",
    "forbidden",
    "rate_limited",
    "error",
]


@dataclass
class MembershipResult:
    """Outcome of checking one guild for one user."""

    guild_id: str
    status: Status
    is_member: bool | None = None
    member: dict[str, Any] | None = None
    status_code: int | None = None
    detail: str | None = None
    elapsed: float = 0.0


class GuildRateLimiter:
    """At least `min_interval` seconds of spacing between pings per guild.

    A request "occupies" a guild from the moment it starts until `min_interval`
    seconds after it finishes; any other request to that guild (retry or
    concurrent caller) waits for the slot to open.
    """

    def __init__(self, min_interval: float) -> None:
        if min_interval < 0:
            raise ValueError("min_interval must be >= 0")
        self.min_interval = float(min_interval)
        self._next_allowed: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._global_next = 0.0

    def _lock(self, guild_id: str) -> asyncio.Lock:
        lock = self._locks.get(guild_id)
        if lock is None:
            lock = self._locks[guild_id] = asyncio.Lock()
        return lock

    async def _wait_until(self, target: float) -> None:
        while True:
            wait = target - time.monotonic()
            if wait <= 0:
                return
            await asyncio.sleep(wait)

    @asynccontextmanager
    async def slot(self, guild_id: str) -> AsyncIterator[None]:
        """Hold the guild's slot for the duration of one HTTP request."""
        async with self._lock(guild_id):
            await self._wait_until(max(self._next_allowed.get(guild_id, 0.0), self._global_next))
            try:
                yield
            finally:
                now = time.monotonic()
                existing = self._next_allowed.get(guild_id, 0.0)
                # Space from the end of this request, and never shorten a
                # deferral that was set from rate-limit headers.
                self._next_allowed[guild_id] = max(existing, now + self.min_interval)

    def defer(self, guild_id: str, seconds: float) -> None:
        """Push a guild's next allowed request out by `seconds`."""
        target = time.monotonic() + max(0.0, seconds)
        self._next_allowed[guild_id] = max(self._next_allowed.get(guild_id, 0.0), target)

    def defer_global(self, seconds: float) -> None:
        """Push every guild's next allowed request out by `seconds`."""
        self._global_next = max(self._global_next, time.monotonic() + max(0.0, seconds))


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bot {token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }


def _retry_after(response: aiohttp.ClientResponse, body: Any) -> float:
    """Best-effort retry delay from a 429 / rate-limit response."""
    if isinstance(body, dict):
        for key in ("retry_after",):
            try:
                if body.get(key) is not None:
                    return float(body[key])
            except (TypeError, ValueError):
                pass
    for header in ("Retry-After", "X-RateLimit-Reset-After"):
        raw = response.headers.get(header)
        if raw is not None:
            try:
                return float(raw)
            except ValueError:
                pass
    return 1.0


class DiscordMembershipChecker:
    """Reusable checker that keeps rate-limit state across calls."""

    def __init__(
        self,
        token: str | None = None,
        *,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        timeout: float = DEFAULT_TIMEOUT,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        token = token or os.environ.get("DISCORD_TOKEN")
        if not token:
            raise ValueError("No token: pass token= or set DISCORD_TOKEN (or add it to .env).")
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        self._token = token
        self.limiter = GuildRateLimiter(min_interval)
        self.timeout = timeout
        self.max_concurrency = max_concurrency
        self.max_retries = max_retries

    async def check_one(
        self, session: aiohttp.ClientSession, user_id: str, guild_id: str
    ) -> MembershipResult:
        url = f"{API_BASE}/guilds/{guild_id}/members/{user_id}"
        started = time.monotonic()
        last_detail = "no response"

        for attempt in range(self.max_retries + 1):
            try:
                async with self.limiter.slot(guild_id):
                    async with session.get(url, headers=_headers(self._token)) as response:
                        status = response.status
                        body = await _decode_body(response)
                        headers = response.headers

                        if status == 200:
                            member = body if isinstance(body, dict) else None
                            ok = bool(
                                member
                                and str((member.get("user") or {}).get("id", "")) == user_id
                            )
                            return MembershipResult(
                                guild_id=guild_id,
                                status="member" if ok else "error",
                                is_member=ok,
                                member=member,
                                status_code=status,
                                detail=None if ok else "200 response for a different user",
                                elapsed=time.monotonic() - started,
                            )

                        if status == 429:
                            delay = _retry_after(response, body)
                            if headers.get("X-RateLimit-Global", "").lower() == "true" or (
                                isinstance(body, dict) and body.get("global")
                            ):
                                self.limiter.defer_global(delay)
                            else:
                                self.limiter.defer(guild_id, delay)
                            last_detail = f"rate limited, retry_after={delay:.2f}s"
                            if attempt < self.max_retries:
                                continue
                            return MembershipResult(
                                guild_id=guild_id,
                                status="rate_limited",
                                is_member=None,
                                status_code=status,
                                detail=last_detail,
                                elapsed=time.monotonic() - started,
                            )

                        # Respect proactive rate-limit headers so the next call
                        # to this guild waits as Discord asked.
                        if headers.get("X-RateLimit-Remaining") == "0":
                            try:
                                reset_after = float(headers.get("X-RateLimit-Reset-After", "0"))
                            except ValueError:
                                reset_after = 0.0
                            self.limiter.defer(guild_id, reset_after)

                        code = body.get("code") if isinstance(body, dict) else None
                        message = body.get("message") if isinstance(body, dict) else None

                        if status == 404 and code == 10013:
                            return MembershipResult(
                                guild_id=guild_id,
                                status="not_member",
                                is_member=False,
                                status_code=status,
                                detail=message or "Unknown Member",
                                elapsed=time.monotonic() - started,
                            )
                        if status == 404 and code == 10004:
                            return MembershipResult(
                                guild_id=guild_id,
                                status="unknown_guild",
                                is_member=None,
                                status_code=status,
                                detail=message or "Unknown Guild",
                                elapsed=time.monotonic() - started,
                            )
                        if status == 403:
                            return MembershipResult(
                                guild_id=guild_id,
                                status="forbidden",
                                is_member=None,
                                status_code=status,
                                detail=message or "Missing Access",
                                elapsed=time.monotonic() - started,
                            )
                        if status == 401:
                            return MembershipResult(
                                guild_id=guild_id,
                                status="error",
                                is_member=None,
                                status_code=status,
                                detail="Invalid or expired token",
                                elapsed=time.monotonic() - started,
                            )
                        return MembershipResult(
                            guild_id=guild_id,
                            status="error",
                            is_member=None,
                            status_code=status,
                            detail=f"HTTP {status}: {message or 'unexpected response'}",
                            elapsed=time.monotonic() - started,
                        )
            except asyncio.TimeoutError:
                last_detail = f"timed out after {self.timeout}s"
                if attempt < self.max_retries:
                    continue
            except aiohttp.ClientError as exc:
                last_detail = f"network error: {exc}"
                if attempt < self.max_retries:
                    continue

        return MembershipResult(
            guild_id=guild_id,
            status="error",
            is_member=None,
            detail=last_detail,
            elapsed=time.monotonic() - started,
        )

    async def check(
        self, user_id: str, guild_ids: Sequence[str]
    ) -> list[MembershipResult]:
        """Check every guild, preserving input order in the results."""
        user_id = str(user_id).strip()
        guild_ids = [str(g).strip() for g in guild_ids]
        if not user_id.isdigit():
            raise ValueError("user_id must be a numeric snowflake")
        bad = [g for g in guild_ids if not g.isdigit()]
        if bad:
            raise ValueError(f"guild IDs must be numeric snowflakes: {bad}")

        semaphore = asyncio.Semaphore(self.max_concurrency)
        timeout = aiohttp.ClientTimeout(total=self.timeout)

        async def guarded(session: aiohttp.ClientSession, guild_id: str) -> MembershipResult:
            async with semaphore:
                return await self.check_one(session, user_id, guild_id)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            return list(
                await asyncio.gather(*(guarded(session, g) for g in guild_ids))
            )


async def _decode_body(response: aiohttp.ClientResponse) -> Any:
    try:
        return await response.json(content_type=None)
    except (aiohttp.ContentTypeError, json.JSONDecodeError, ValueError):
        text = await response.text()
        return text or None


async def check_memberships(
    user_id: str,
    guild_ids: Iterable[str],
    *,
    token: str | None = None,
    min_interval: float = DEFAULT_MIN_INTERVAL,
    timeout: float = DEFAULT_TIMEOUT,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> list[MembershipResult]:
    """One-shot convenience wrapper around DiscordMembershipChecker."""
    checker = DiscordMembershipChecker(
        token,
        min_interval=min_interval,
        timeout=timeout,
        max_concurrency=max_concurrency,
        max_retries=max_retries,
    )
    return await checker.check(user_id, list(guild_ids))


def load_weights(path: str | os.PathLike[str]) -> dict[str, float]:
    """Load per-guild importance weights from {"guild_id": number, ...}."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("weights file must contain a JSON object")
    weights: dict[str, float] = {}
    for guild_id, value in raw.items():
        if isinstance(value, bool):
            raise ValueError(f"weight for {guild_id} must be a non-negative number")
        try:
            weight = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"weight for {guild_id} must be a number") from exc
        if weight < 0:
            raise ValueError(f"weight for {guild_id} must be non-negative")
        weights[str(guild_id)] = weight
    return weights


def build_hit_map(
    user_id: str,
    results: Iterable[MembershipResult],
    *,
    weights: Mapping[str, float] | None = None,
    default_weight: float = 1.0,
) -> dict[str, Any]:
    """Group results into weighted hits, misses, and unknown outcomes."""
    if default_weight < 0:
        raise ValueError("default_weight must be non-negative")
    weights = weights or {}
    groups: dict[str, list[dict[str, Any]]] = {"hits": [], "misses": [], "unknown": []}

    for result in results:
        weight = float(weights.get(result.guild_id, default_weight))
        if weight < 0:
            raise ValueError(f"weight for {result.guild_id} must be non-negative")
        outcome = "hits" if result.is_member is True else (
            "misses" if result.is_member is False else "unknown"
        )
        groups[outcome].append({
            "guild_id": result.guild_id,
            "status": result.status,
            "is_member": result.is_member,
            "weight": weight,
            "http_status": result.status_code,
            "elapsed_seconds": round(result.elapsed, 3),
            "detail": result.detail,
        })

    for entries in groups.values():
        entries.sort(key=lambda entry: (-entry["weight"], entry["guild_id"]))
    hit_weight = sum(entry["weight"] for entry in groups["hits"])
    miss_weight = sum(entry["weight"] for entry in groups["misses"])
    known_weight = hit_weight + miss_weight

    return {
        "schema_version": 1,
        "user_id": str(user_id),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "guilds": sum(len(entries) for entries in groups.values()),
            "hits": len(groups["hits"]),
            "misses": len(groups["misses"]),
            "unknown": len(groups["unknown"]),
            "hit_weight": hit_weight,
            "miss_weight": miss_weight,
            "weighted_hit_ratio": hit_weight / known_weight if known_weight else None,
        },
        **groups,
    }


def write_hit_map_json(report: Mapping[str, Any], path: str | os.PathLike[str]) -> None:
    Path(path).write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def write_hit_map_csv(report: Mapping[str, Any], path: str | os.PathLike[str]) -> None:
    """Write one flat CSV row per guild, with an explicit outcome column."""
    columns = [
        "user_id", "generated_at", "outcome", "guild_id", "status", "is_member",
        "weight", "http_status", "elapsed_seconds", "detail",
    ]
    with Path(path).open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for outcome in ("hits", "misses", "unknown"):
            for entry in report[outcome]:
                writer.writerow({
                    "user_id": report["user_id"],
                    "generated_at": report["generated_at"],
                    "outcome": outcome,
                    **{column: entry[column] for column in columns[3:]},
                })


def _format(result: MembershipResult) -> str:
    mark = {True: "YES", False: "NO ", None: " ? "}[result.is_member]
    extra = f" - {result.detail}" if result.detail else ""
    return f"[{mark}] guild {result.guild_id} ({result.status}, {result.elapsed:.2f}s){extra}"


async def _cli() -> int:
    parser = argparse.ArgumentParser(description="Check guild membership for a Discord user.")
    parser.add_argument("user_id")
    parser.add_argument("guild_ids", nargs="+")
    parser.add_argument("--min-interval", type=float, default=DEFAULT_MIN_INTERVAL,
                        help="Minimum seconds between pings to the same guild (default 5).")
    parser.add_argument("--max-concurrency", type=int, default=DEFAULT_MAX_CONCURRENCY)
    parser.add_argument("--token", default=None)
    parser.add_argument("--weights", help="JSON file mapping guild IDs to importance weights.")
    parser.add_argument("--default-weight", type=float, default=1.0)
    parser.add_argument("--json", dest="json_path", help="Write the grouped hit map as JSON.")
    parser.add_argument("--csv", dest="csv_path", help="Write the grouped hit map as CSV.")
    args = parser.parse_args()

    try:
        weights = load_weights(args.weights) if args.weights else {}
        results = await check_memberships(
            args.user_id,
            args.guild_ids,
            token=args.token,
            min_interval=args.min_interval,
            max_concurrency=args.max_concurrency,
        )
        report = build_hit_map(
            args.user_id, results, weights=weights, default_weight=args.default_weight
        )
        if args.json_path:
            write_hit_map_json(report, args.json_path)
        if args.csv_path:
            write_hit_map_csv(report, args.csv_path)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    for result in results:
        print(_format(result))
    print(
        f"summary: {report['summary']['hits']} hits, "
        f"{report['summary']['misses']} misses, "
        f"{report['summary']['unknown']} unknown; "
        f"weighted hits={report['summary']['hit_weight']:g}"
    )
    if any(r.status in ("error", "rate_limited", "forbidden") for r in results):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_cli()))
