from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from river_gateway.auth import (
    OAuthSession,
    TokenSet,
    TokenStore,
    complete_authorization,
    make_authorization_request,
)
from river_gateway.config import Settings


def test_authorization_request_uses_pkce_s256_and_loopback() -> None:
    settings = Settings(token_file=Path("/tmp/unused"))
    request = make_authorization_request(settings, 18765)
    parsed = urlsplit(request.url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert query["client_id"] == ["river-pilot"]
    assert query["response_type"] == ["code"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == ["http://127.0.0.1:18765/auth/callback"]
    assert len(query["code_challenge"][0]) == 43
    assert len(request.verifier) == 86
    assert len(query["state"][0]) >= 40


async def test_concurrent_expired_access_token_rotates_once(tmp_path: Path) -> None:
    settings = Settings(token_file=tmp_path / "auth.json", device_name="test-device")
    TokenStore(settings.token_file).save(
        TokenSet(
            access_token="old",
            refresh_token="original-refresh",
            expires_at=1,
            issuer=settings.oauth_base_url,
            client_id=settings.client_id,
        )
    )
    token_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        token_calls += 1
        form = parse_qs(request.content.decode())
        assert form == {
            "grant_type": ["refresh_token"],
            "refresh_token": ["original-refresh"],
            "client_id": ["river-pilot"],
            "device_name": ["test-device"],
        }
        await asyncio.sleep(0.02)
        return httpx.Response(
            200,
            request=request,
            json={
                "access_token": "rotated-access",
                "refresh_token": "rotated-refresh",
                "expires_in": 7200,
                "token_type": "Bearer",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        session = OAuthSession(settings, client, clock=lambda: 10.0)
        values = await asyncio.gather(*(session.access_token() for _ in range(20)))
    assert values == ["rotated-access"] * 20
    assert token_calls == 1
    saved = TokenStore(settings.token_file).load(settings)
    assert saved is not None
    assert saved.refresh_token == "rotated-refresh"
    assert saved.expires_at == 7210.0


async def test_authorization_code_exchange_uses_pkce_and_sends_device_name(
    tmp_path: Path,
) -> None:
    settings = Settings(token_file=tmp_path / "auth.json", device_name="local-test")
    request = make_authorization_request(settings, 18765)

    async def handler(http_request: httpx.Request) -> httpx.Response:
        form = parse_qs(http_request.content.decode())
        assert form == {
            "grant_type": ["authorization_code"],
            "code": ["callback-code"],
            "redirect_uri": [request.redirect_uri],
            "client_id": ["river-pilot"],
            "code_verifier": [request.verifier],
            "device_name": ["local-test"],
        }
        return httpx.Response(
            200,
            request=http_request,
            json={
                "access_token": "issued-access-value",
                "refresh_token": "issued-refresh-value",
                "expires_in": 3600,
                "token_type": "Bearer",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tokens = await complete_authorization(
            settings,
            client,
            TokenStore(settings.token_file),
            request,
            "callback-code",
        )
    assert tokens.access_token == "issued-access-value"
    assert tokens.refresh_token == "issued-refresh-value"
    assert settings.token_file.stat().st_mode & 0o777 == 0o600
