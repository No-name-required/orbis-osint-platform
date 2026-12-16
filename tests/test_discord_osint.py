from __future__ import annotations

from fastapi import HTTPException
from fastapi.testclient import TestClient

import app.discord_osint as discord_osint
import app.main as main_module
from app.discord_osint import TTLCache, normalise_public_user, validate_snowflake
from app.main import app

USER_ID = "1577662231062126734"
GUILD_ID = "1577064533493678191"


def client_without_startup_probe(monkeypatch) -> TestClient:
    monkeypatch.setattr(main_module, "_token", lambda: "")
    return TestClient(app)


def test_public_user_normalisation() -> None:
    result = normalise_public_user(
        {
            "id": USER_ID,
            "username": "Example",
            "global_name": "Example Display",
            "discriminator": "0",
            "avatar": "a_avatar",
            "banner": "banner_hash",
            "accent_color": 0x12AB34,
            "public_flags": (1 << 0) | (1 << 23),
        }
    )
    assert result["display_name"] == "Example Display"
    assert result["avatar_url"].endswith("/a_avatar.gif?size=1024")
    assert result["banner_url"].endswith("/banner_hash.png?size=1024")
    assert result["accent_color_hex"] == "#12AB34"
    assert {badge["code"] for badge in result["badges"]} == {"staff", "active_developer"}
    assert result["created_at"].endswith("Z")


def test_user_route_and_existing_health(monkeypatch) -> None:
    async def fake_user(user_id: str):
        assert user_id == USER_ID
        return {"user": {"id": user_id, "username": "Example"}, "mode": "live"}

    monkeypatch.setattr(discord_osint.client, "user", fake_user)
    with client_without_startup_probe(monkeypatch) as client:
        response = client.get(f"/api/discord/user/{USER_ID}")
        assert response.status_code == 200
        assert response.json()["user"]["username"] == "Example"

        health = client.get("/api/health")
        assert health.status_code == 200
        assert "status" in health.json()


def test_server_route_with_invite(monkeypatch) -> None:
    async def fake_server(guild_id: str, invite_code: str | None = None):
        assert guild_id == GUILD_ID
        assert invite_code == "example-invite"
        return {
            "server": {"id": guild_id, "name": "Example Guild"},
            "invite": {"code": invite_code},
            "mode": "live",
        }

    monkeypatch.setattr(discord_osint.client, "server", fake_server)
    with client_without_startup_probe(monkeypatch) as client:
        response = client.get(f"/api/discord/server/{GUILD_ID}?invite=example-invite")
        assert response.status_code == 200
        assert response.json()["server"]["name"] == "Example Guild"
        assert response.json()["invite"]["code"] == "example-invite"


def test_invalid_ids_and_invite_are_rejected(monkeypatch) -> None:
    with client_without_startup_probe(monkeypatch) as client:
        assert client.get("/api/discord/user/not-a-snowflake").status_code == 422
        assert client.get("/api/discord/server/1234").status_code == 422
        response = client.get(
            f"/api/discord/server/{GUILD_ID}?invite=https%3A%2F%2Fdiscord.gg%2Ftest"
        )
        assert response.status_code == 422


def test_upstream_not_found_preserves_error_format(monkeypatch) -> None:
    async def missing_user(user_id: str):
        raise HTTPException(404, f"Discord user {user_id} was not found")

    monkeypatch.setattr(discord_osint.client, "user", missing_user)
    with client_without_startup_probe(monkeypatch) as client:
        response = client.get(f"/api/discord/user/{USER_ID}")
        assert response.status_code == 404
        assert response.json() == {"detail": f"Discord user {USER_ID} was not found"}


def test_ttl_cache_and_snowflake_validation() -> None:
    cache = TTLCache(60, 2)
    assert cache.get("missing") == (False, None)
    cache.set("user", {"id": USER_ID})
    assert cache.get("user") == (True, {"id": USER_ID})
    assert validate_snowflake(USER_ID) == USER_ID

    for invalid in ("0", "1234", "1" * 21, "18446744073709551616"):
        try:
            validate_snowflake(invalid)
        except HTTPException as exc:
            assert exc.status_code == 422
        else:
            raise AssertionError(f"invalid snowflake accepted: {invalid}")
