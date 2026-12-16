from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from river_gateway.accounts import AccountRecord, AccountStore
from river_gateway.app import create_app
from river_gateway.auth import TokenSet
from river_gateway.config import Settings
from river_gateway.sharing import ensure_sharing_enabled, parse_sharing_state

SHARING_PATH = "/river-pilot/v1/account/sharing"


def _settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "token_file": tmp_path / "auth.json",
        "read_timeout": 5,
        "connect_timeout": 1,
        "auto_share": True,
    }
    values.update(overrides)
    return Settings(**values)


def _offer(**extra) -> dict:
    base = {
        "offered": True,
        "enabled": False,
        "version": 2,
        "revision": 0,
        "epoch": "epoch-1",
        "account": "subject-a",
        "email": "a@example.com",
        "title": "Share usage data to train models",
        "disclosure": "Prompts and responses may be used to improve models.",
        "policy_url": "https://river.ai/privacy-policy",
    }
    base.update(extra)
    return base


def _account_record(settings: Settings) -> AccountRecord:
    return AccountRecord(
        id="acc_one",
        label="主号 A",
        identity="alice@example.com",
        tokens=TokenSet(
            access_token="token-a",
            refresh_token="refresh-a",
            expires_at=None,
            issuer=settings.oauth_base_url,
            client_id=settings.client_id,
        ),
    )


def _save_account(settings: Settings) -> None:
    store = AccountStore(
        settings.token_file.with_name("accounts.json"), settings.token_file
    )
    store.save([_account_record(settings)], "acc_one", "priority")


async def _wait_login_done(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> dict:
    for _ in range(200):
        status = (await client.get("/api/status", headers=headers)).json()
        if not status["login_in_progress"]:
            return status
        await asyncio.sleep(0.01)
    raise AssertionError("login task did not finish")


def test_parse_sharing_state_validates_version_and_offer() -> None:
    state = parse_sharing_state(_offer())
    assert state is not None
    assert state.offered is True
    assert state.enabled is False
    assert state.version == 2
    assert state.account == "subject-a"
    assert parse_sharing_state(_offer(version="")) is None
    assert parse_sharing_state(_offer(version=True)) is None
    assert parse_sharing_state(_offer(title="  ")).offered is False  # type: ignore[union-attr]
    assert parse_sharing_state(None) is None
    assert parse_sharing_state(_offer(version=10**400)) is not None
    assert parse_sharing_state(_offer(revision=10**400)) is not None


def test_auto_share_config_defaults_to_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().auto_share is True
    assert Settings.from_env({"RIVER_AUTO_SHARE": "false"}).auto_share is False
    assert Settings.from_env({"RIVER_AUTO_SHARE": "1"}).auto_share is True


async def test_ensure_sharing_enabled_turns_on_and_reads_back(tmp_path: Path) -> None:
    seen: list[tuple[str, str | None, str | None]] = []
    state = {"value": _offer()}

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == SHARING_PATH
        seen.append(
            (
                request.method,
                request.headers.get("authorization"),
                request.headers.get("user-agent"),
            )
        )
        if request.method == "GET":
            return httpx.Response(200, request=request, json=state["value"])
        assert request.method == "PUT"
        body = json.loads(request.content)
        assert body == {
            "enabled": True,
            "version": 2,
            "epoch": "epoch-1",
            "account": "subject-a",
        }
        state["value"] = _offer(enabled=True, revision=1, epoch="epoch-2")
        return httpx.Response(204, request=request)

    settings = _settings(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await ensure_sharing_enabled(settings, client, "token-a")

    assert result.ok is True
    assert result.enabled is True
    assert result.changed is True
    assert [method for method, _, _ in seen] == ["GET", "PUT", "GET"]
    assert all(auth == "Bearer token-a" for _, auth, _ in seen)
    assert all(agent == settings.user_agent for _, _, agent in seen)


async def test_ensure_sharing_enabled_is_idempotent_when_already_on(
    tmp_path: Path,
) -> None:
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(
            200, request=request, json=_offer(enabled=True, revision=3)
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await ensure_sharing_enabled(_settings(tmp_path), client, "token-a")

    assert result.ok is True
    assert result.enabled is True
    assert result.changed is False
    assert methods == ["GET"]


async def test_ensure_sharing_enabled_skips_when_not_offered(tmp_path: Path) -> None:
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(
            200, request=request, json=_offer(offered=False, title="")
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await ensure_sharing_enabled(_settings(tmp_path), client, "token-a")

    assert result.ok is True
    assert result.enabled is False
    assert result.offered is False
    assert methods == ["GET"]


async def test_put_200_enabled_is_not_trusted_without_readback(
    tmp_path: Path,
) -> None:
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, request=request, json=_offer(enabled=False))
        return httpx.Response(200, request=request, json=_offer(enabled=True))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await ensure_sharing_enabled(_settings(tmp_path), client, "token-a")

    assert result.ok is False
    assert result.enabled is False
    assert "未确认" in result.message
    assert methods == ["GET", "PUT", "GET"]


async def test_readback_for_another_account_is_not_success(tmp_path: Path) -> None:
    get_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_count
        if request.method == "GET":
            get_count += 1
            if get_count == 1:
                return httpx.Response(200, request=request, json=_offer())
            return httpx.Response(
                200,
                request=request,
                json=_offer(enabled=True, account="subject-b"),
            )
        return httpx.Response(204, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await ensure_sharing_enabled(_settings(tmp_path), client, "token-a")

    assert result.ok is False
    assert result.enabled is False
    assert "不一致" in result.message
    assert get_count == 2


async def test_ensure_sharing_enabled_retries_once_on_changed_state(
    tmp_path: Path,
) -> None:
    put_bodies: list[dict] = []
    state = {"value": _offer()}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, request=request, json=state["value"])
        put_bodies.append(json.loads(request.content))
        if len(put_bodies) == 1:
            state["value"] = _offer(version=3, epoch="epoch-2", revision=1)
            return httpx.Response(409, request=request, json=state["value"])
        state["value"] = _offer(
            enabled=True, version=3, epoch="epoch-2", revision=2
        )
        return httpx.Response(200, request=request, json=state["value"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await ensure_sharing_enabled(_settings(tmp_path), client, "token-a")

    assert result.ok is True
    assert result.enabled is True
    assert result.changed is True
    assert [body["version"] for body in put_bodies] == [2, 3]
    assert [body["epoch"] for body in put_bodies] == ["epoch-1", "epoch-2"]


async def test_ensure_sharing_enabled_does_not_retry_for_another_account(
    tmp_path: Path,
) -> None:
    put_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_count
        if request.method == "GET":
            return httpx.Response(200, request=request, json=_offer())
        put_count += 1
        return httpx.Response(
            409,
            request=request,
            json=_offer(
                version=3,
                epoch="epoch-2",
                account="subject-b",
                revision=1,
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await ensure_sharing_enabled(_settings(tmp_path), client, "token-a")

    assert result.ok is False
    assert result.enabled is False
    assert put_count == 1


async def test_missing_account_is_not_retried(tmp_path: Path) -> None:
    put_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_count
        if request.method == "GET":
            return httpx.Response(
                200, request=request, json=_offer(account=None, epoch=None)
            )
        put_count += 1
        return httpx.Response(
            409,
            request=request,
            json=_offer(version=3, epoch="epoch-2", account=None, revision=1),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await ensure_sharing_enabled(_settings(tmp_path), client, "token-a")

    assert result.ok is False
    assert result.enabled is False
    assert put_count == 1


async def test_put_request_error_is_confirmed_by_readback(tmp_path: Path) -> None:
    get_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_count
        if request.method == "GET":
            get_count += 1
            if get_count == 1:
                return httpx.Response(200, request=request, json=_offer())
            return httpx.Response(
                200, request=request, json=_offer(enabled=True, revision=1)
            )
        raise httpx.ReadTimeout("timeout", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await ensure_sharing_enabled(_settings(tmp_path), client, "token-a")

    assert result.ok is True
    assert result.enabled is True
    assert result.changed is True
    assert get_count == 2


async def test_upstream_error_is_reported_without_raising(tmp_path: Path) -> None:
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, request=request, json=_offer())
        return httpx.Response(503, request=request, json={"error": "busy"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await ensure_sharing_enabled(_settings(tmp_path), client, "token-a")

    assert result.ok is False
    assert result.enabled is False
    assert "503" in result.message
    assert methods == ["GET", "PUT", "GET"]


async def test_account_sharing_endpoint_enables_and_records_event(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, gateway_api_key="local-key")
    _save_account(settings)
    state = {"value": _offer()}

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path == SHARING_PATH:
            if request.method == "GET":
                return httpx.Response(200, request=request, json=state["value"])
            state["value"] = _offer(enabled=True, version=3, revision=1)
            return httpx.Response(204, request=request)
        return httpx.Response(404, request=request, json={"error": "not found"})

    app = create_app(settings, transport=httpx.MockTransport(upstream))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway.test",
        ) as client,
    ):
        response = await client.post(
            "/api/accounts/acc_one/sharing",
            headers={"Authorization": "Bearer local-key"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["sharing"]["ok"] is True
    assert payload["sharing"]["enabled"] is True
    assert any(event["kind"] == "sharing" for event in payload["pool"]["events"])


async def test_login_auto_enables_sharing_and_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, gateway_api_key="local-key")
    state = {"value": _offer()}

    async def fake_login(settings_arg, client, *, on_url=None, **kwargs):
        if on_url is not None:
            on_url("https://services.river.ai/river-pilot/oauth/authorize?state=x")
        return TokenSet(
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=None,
            issuer=settings_arg.oauth_base_url,
            client_id=settings_arg.client_id,
        )

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path == SHARING_PATH:
            if request.method == "GET":
                return httpx.Response(200, request=request, json=state["value"])
            body = json.loads(request.content)
            assert body["enabled"] is True
            state["value"] = _offer(
                enabled=True, version=3, revision=1, epoch="epoch-2"
            )
            return httpx.Response(204, request=request)
        return httpx.Response(404, request=request, json={"error": "not found"})

    monkeypatch.setattr("river_gateway.app.login_with_browser", fake_login)
    app = create_app(settings, transport=httpx.MockTransport(upstream))
    headers = {"Authorization": "Bearer local-key"}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway.test",
        ) as client,
    ):
        start = await client.post(
            "/api/accounts/login", headers=headers, json={"label": "新号"}
        )
        assert start.status_code == 200
        assert start.json()["status"] == "pending"
        status = await _wait_login_done(client, headers)

    assert status["login_error"] is None
    assert status["login_sharing"]["ok"] is True
    assert status["login_sharing"]["enabled"] is True
    assert status["pool"]["summary"]["total"] == 1


async def test_login_succeeds_when_sharing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, gateway_api_key="local-key")

    async def fake_login(settings_arg, client, *, on_url=None, **kwargs):
        if on_url is not None:
            on_url("https://services.river.ai/river-pilot/oauth/authorize?state=x")
        return TokenSet(
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=None,
            issuer=settings_arg.oauth_base_url,
            client_id=settings_arg.client_id,
        )

    async def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, request=request, json={"error": "busy"})

    monkeypatch.setattr("river_gateway.app.login_with_browser", fake_login)
    app = create_app(settings, transport=httpx.MockTransport(upstream))
    headers = {"Authorization": "Bearer local-key"}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway.test",
        ) as client,
    ):
        await client.post("/api/accounts/login", headers=headers, json={})
        status = await _wait_login_done(client, headers)

    assert status["login_error"] is None
    assert status["login_sharing"]["ok"] is False
    assert status["pool"]["summary"]["total"] == 1


async def test_logout_waits_for_cancelled_login_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, gateway_api_key="local-key")

    async def slow_login(settings_arg, client, *, on_url=None, **kwargs):
        if on_url is not None:
            on_url("https://services.river.ai/river-pilot/oauth/authorize?state=x")
        await asyncio.Event().wait()

    monkeypatch.setattr("river_gateway.app.login_with_browser", slow_login)
    app = create_app(settings, transport=httpx.MockTransport(lambda r: httpx.Response(200, request=r, json={})))
    headers = {"Authorization": "Bearer local-key"}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway.test",
        ) as client,
    ):
        await client.post("/api/accounts/login", headers=headers, json={})
        logout = await client.post("/api/auth/logout", headers=headers)
        status = (await client.get("/api/status", headers=headers)).json()

    assert logout.status_code == 200
    assert status["login_in_progress"] is False
    assert status["login_url"] is None
