from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from river_gateway.accounts import AccountRecord, AccountStore
from river_gateway.app import create_app
from river_gateway.auth import TokenSet, TokenStore
from river_gateway.config import Settings

LOCAL_KEY = "ui-test-gateway-key"


def _settings(tmp_path: Path, *, gateway_api_key: str | None = LOCAL_KEY) -> Settings:
    return Settings(
        token_file=tmp_path / "auth.json",
        gateway_api_key=gateway_api_key,
        read_timeout=5,
        connect_timeout=1,
    )


def _save_token(value: Settings, access: str = "access-token-1") -> None:
    TokenStore(value.token_file).save(
        TokenSet(
            access_token=access,
            refresh_token="refresh-token-1",
            expires_at=None,
            issuer=value.oauth_base_url,
            client_id=value.client_id,
        )
    )


def _save_two_accounts(value: Settings) -> None:
    store = AccountStore(value.token_file.with_name("accounts.json"), value.token_file)
    acc1 = AccountRecord(
        id="acc_one",
        label="主号 A",
        identity="alice@example.com",
        tokens=TokenSet(
            access_token="token-a",
            refresh_token="refresh-a",
            expires_at=None,
            issuer=value.oauth_base_url,
            client_id=value.client_id,
        ),
    )
    acc2 = AccountRecord(
        id="acc_two",
        label="备用号 B",
        identity="bob@example.com",
        tokens=TokenSet(
            access_token="token-b",
            refresh_token="refresh-b",
            expires_at=None,
            issuer=value.oauth_base_url,
            client_id=value.client_id,
        ),
    )
    store.save([acc1, acc2], "acc_one", "priority")


@asynccontextmanager
async def _gateway(value: Settings, handler):
    app = create_app(value, transport=httpx.MockTransport(handler))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway.test",
        ) as client,
    ):
        yield client


@pytest.mark.asyncio
async def test_root_serves_dashboard_html_without_chat_and_json_for_api(
    tmp_path: Path,
) -> None:
    value = _settings(tmp_path, gateway_api_key=None)

    async def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, json={})

    async with _gateway(value, upstream) as client:
        html_res = await client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
        assert html_res.status_code == 200
        assert "text/html" in html_res.headers["content-type"]
        assert "多账号与额度控制台" in html_res.text
        assert "chat-input" not in html_res.text

        json_res = await client.get("/", headers={"Accept": "application/json"})
        assert json_res.status_code == 200
        assert json_res.json()["service"] == "river-pilot-gateway"

        css_res = await client.get("/static/styles.css")
        assert css_res.status_code == 200
        assert "[hidden]" in css_res.text

        js_res = await client.get("/static/app.js")
        assert js_res.status_code == 200


@pytest.mark.asyncio
async def test_api_status_imports_legacy_token_and_respects_gateway_key(
    tmp_path: Path,
) -> None:
    value = _settings(tmp_path, gateway_api_key=LOCAL_KEY)
    _save_token(value)

    async def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, json={})

    async with _gateway(value, upstream) as client:
        unauth = await client.get("/api/status")
        assert unauth.status_code == 200
        unauth_data = unauth.json()
        assert unauth_data["gateway_key_required"] is True
        assert unauth_data["gateway_key_valid"] is False
        assert "pool" not in unauth_data

        auth = await client.get(
            "/api/status", headers={"Authorization": f"Bearer {LOCAL_KEY}"}
        )
        assert auth.status_code == 200
        auth_data = auth.json()
        assert auth_data["authenticated"] is True
        assert auth_data["pool"]["summary"]["total"] == 1
        assert auth_data["pool"]["accounts"][0]["id"] == "default"


@pytest.mark.asyncio
async def test_auto_failover_switches_account_on_quota_exhausted_and_tracks_quota_headers(
    tmp_path: Path,
) -> None:
    value = _settings(tmp_path, gateway_api_key=LOCAL_KEY)
    _save_two_accounts(value)
    seen_auth: list[str] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        auth = request.headers["authorization"]
        seen_auth.append(auth)
        if auth == "Bearer token-a":
            return httpx.Response(
                429,
                request=request,
                headers={"retry-after": "120", "x-ratelimit-limit-requests": "100", "x-ratelimit-remaining-requests": "0"},
                json={"error": {"code": "quota_exhausted", "message": "Quota exhausted"}},
            )
        return httpx.Response(
            200,
            request=request,
            headers={
                "x-ratelimit-limit-requests": "100",
                "x-ratelimit-remaining-requests": "75",
                "x-ratelimit-limit-tokens": "100000",
                "x-ratelimit-remaining-tokens": "80000",
            },
            json={"object": "list", "data": [{"id": "kimi", "owned_by": "river"}]},
        )

    headers = {"Authorization": f"Bearer {LOCAL_KEY}"}
    async with _gateway(value, upstream) as client:
        res = await client.get("/v1/models", headers=headers)
        assert res.status_code == 200
        assert res.json()["data"][0]["id"] == "kimi"
        assert seen_auth == ["Bearer token-a", "Bearer token-b"]

        pool_res = await client.get("/api/accounts", headers=headers)
        assert pool_res.status_code == 200
        pool = pool_res.json()
        assert pool["active_account_id"] == "acc_two"
        acc_by_id = {a["id"]: a for a in pool["accounts"]}
        assert acc_by_id["acc_one"]["status"] == "cooldown"
        assert acc_by_id["acc_one"]["remaining_percent"] == 0.0
        assert acc_by_id["acc_two"]["status"] == "healthy"
        assert acc_by_id["acc_two"]["remaining_percent"] == 80.0
        assert acc_by_id["acc_two"]["quota"]["requests_remaining"] == 75
        assert any(ev["kind"] == "failover" for ev in pool["events"])


@pytest.mark.asyncio
async def test_account_management_endpoints_strategy_budget_and_delete(
    tmp_path: Path,
) -> None:
    value = _settings(tmp_path, gateway_api_key=LOCAL_KEY)
    _save_two_accounts(value)
    revoked: list[str] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/revoke"):
            revoked.append(request.content.decode())
            return httpx.Response(200, request=request, json={"ok": True})
        return httpx.Response(
            200,
            request=request,
            headers={"x-ratelimit-limit-requests": "50", "x-ratelimit-remaining-requests": "40"},
            json={"object": "list", "data": []},
        )

    headers = {"Authorization": f"Bearer {LOCAL_KEY}"}
    async with _gateway(value, upstream) as client:
        # Switch strategy to round_robin
        st_res = await client.post(
            "/api/accounts/strategy",
            headers=headers,
            json={"strategy": "round_robin"},
        )
        assert st_res.status_code == 200
        assert st_res.json()["strategy"] == "round_robin"

        # Update label & local budget on acc_one
        patch_res = await client.patch(
            "/api/accounts/acc_one",
            headers=headers,
            json={"label": "工作主号", "budget_tokens": 50000},
        )
        assert patch_res.status_code == 200
        acc1 = next(a for a in patch_res.json()["accounts"] if a["id"] == "acc_one")
        assert acc1["label"] == "工作主号"
        assert acc1["quota"]["budget_tokens"] == 50000
        assert acc1["remaining_percent"] == 100.0

        # Probe refresh single account
        ref_res = await client.post("/api/accounts/acc_two/refresh", headers=headers)
        assert ref_res.status_code == 200
        acc2 = next(a for a in ref_res.json()["accounts"] if a["id"] == "acc_two")
        assert acc2["quota"]["requests_remaining"] == 40
        assert acc2["remaining_percent"] == 80.0

        # Activate acc_two
        act_res = await client.post("/api/accounts/acc_two/activate", headers=headers)
        assert act_res.status_code == 200
        assert act_res.json()["active_account_id"] == "acc_two"

        # Delete acc_one
        del_res = await client.delete("/api/accounts/acc_one", headers=headers)
        assert del_res.status_code == 200
        assert del_res.json()["summary"]["total"] == 1
        assert len(revoked) == 1
