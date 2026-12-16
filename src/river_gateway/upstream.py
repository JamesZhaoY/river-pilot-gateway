from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Mapping
from typing import Any, Literal

import httpx

from .accounts import AccountPool
from .auth import OAuthRefusedError, OAuthSession
from .config import Settings
from .errors import GatewayError, ReauthenticationRequired, UpstreamError

Wire = Literal["responses", "messages", "interactions"]
_INVALID_TOKEN = re.compile(r'(?:^|[\s,;])error\s*=\s*"invalid_token"', re.IGNORECASE)
_MAX_ERROR_BODY = 1024 * 1024


def wire_for_owner(owner: str | None) -> Wire:
    normalized = (owner or "").strip().lower()
    if normalized == "anthropic":
        return "messages"
    if normalized == "gemini":
        return "interactions"
    return "responses"


def request_id_from(headers: httpx.Headers) -> str | None:
    return headers.get("x-river-request-id") or headers.get("x-request-id")


def _extract_error(payload: object) -> tuple[str, str | None]:
    if not isinstance(payload, dict):
        return "", None
    error = payload.get("error")
    if isinstance(error, str):
        return error, error
    if isinstance(error, dict):
        message_value = error.get("message")
        code_value = error.get("code") or error.get("type")
        message = message_value if isinstance(message_value, str) else ""
        code = str(code_value) if code_value is not None else None
        return message, code
    message_value = payload.get("message")
    return (message_value if isinstance(message_value, str) else ""), None


async def read_bounded_body(response: httpx.Response, limit: int) -> bytes:
    output = bytearray()
    async for chunk in response.aiter_bytes():
        remaining = limit - len(output)
        if remaining <= 0:
            break
        output.extend(chunk[:remaining])
        if len(chunk) > remaining:
            break
    return bytes(output)


class UpstreamClient:
    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient,
        session: OAuthSession,
        *,
        pool: AccountPool | None = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.session = session
        self.pool = pool

    async def post(self, wire: Wire, payload: dict[str, Any]) -> httpx.Response:
        if wire == "messages":
            url = f"{self.settings.api_base_url}/messages"
            headers = {"anthropic-version": "2023-06-01"}
        elif wire == "interactions":
            url = f"{self.settings.beta_base_url}/interactions"
            headers = {"Api-Revision": "2026-05-20"}
        else:
            url = f"{self.settings.api_base_url}/responses"
            headers = {}
        return await self._send("POST", url, payload, headers, count_request=True)

    async def list_models(self) -> tuple[list[dict[str, Any]], httpx.Headers]:
        url = f"{self.settings.api_base_url}/models?limit=1000"
        response = await self._send("GET", url, None, {}, count_request=False)
        try:
            body = await read_bounded_body(response, 8 * 1024 * 1024)
        finally:
            await response.aclose()
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as error:
            raise UpstreamError(
                "River returned an invalid model list.",
                status_code=502,
                code="invalid_upstream_response",
            ) from error
        if isinstance(payload, dict) and isinstance(payload.get("data"), list):
            models = [item for item in payload["data"] if isinstance(item, dict)]
        elif isinstance(payload, list):
            models = [item for item in payload if isinstance(item, dict)]
        else:
            raise UpstreamError(
                "River returned an unexpected model list.",
                status_code=502,
                code="invalid_upstream_response",
            )
        return models, response.headers

    async def probe_account(self, account_id: str) -> None:
        """Probe a specific account against /v1/models?limit=1 to refresh quota headers & health."""
        if self.pool is None:
            return
        url = f"{self.settings.api_base_url}/models?limit=1"
        try:
            response = await self._send_with_account(
                account_id, "GET", url, None, {}, count_request=False
            )
        except (OAuthRefusedError, ReauthenticationRequired) as error:
            await self.pool.record_account_failure(
                account_id,
                status_code=401,
                error_code="reauth_required",
                message=error.message,
                headers={},
            )
            return
        if response.is_success:
            try:
                await response.aread()
            finally:
                await response.aclose()
            await self.pool.record_response_headers(
                account_id, response.headers, succeeded=True, count_request=False
            )
            return
        err = await self._parse_upstream_error(response)
        await self.pool.record_account_failure(
            account_id,
            status_code=err.status_code,
            error_code=err.code,
            message=err.message,
            headers=response.headers,
        )

    async def _send_with_account(
        self,
        account_id: str,
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        extra_headers: Mapping[str, str],
        *,
        count_request: bool,
    ) -> httpx.Response:
        assert self.pool is not None
        rejected_token: str | None = None
        for attempt in range(2):
            token = (
                await self.pool.refresh_after_for(account_id, rejected_token)
                if attempt == 1 and rejected_token is not None
                else await self.pool.access_token_for(account_id)
            )
            headers = {
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                "User-Agent": self.settings.user_agent,
                **extra_headers,
            }
            request = self.client.build_request(
                method,
                url,
                headers=headers,
                json=payload,
                timeout=httpx.Timeout(
                    self.settings.read_timeout,
                    connect=self.settings.connect_timeout,
                    write=max(self.settings.connect_timeout, 60.0),
                    pool=self.settings.connect_timeout,
                ),
            )
            try:
                response = await self.client.send(request, stream=True)
            except httpx.PoolTimeout as error:
                raise GatewayError(
                    "The local upstream connection pool is busy.",
                    status_code=503,
                    error_type="server_error",
                    code="gateway_busy",
                ) from error
            except httpx.TimeoutException as error:
                raise GatewayError(
                    "Timed out waiting for River.",
                    status_code=504,
                    error_type="api_timeout_error",
                    code="upstream_timeout",
                ) from error
            except httpx.RequestError as error:
                raise GatewayError(
                    f"Could not reach River: {error}",
                    status_code=502,
                    error_type="api_connection_error",
                    code="upstream_unavailable",
                ) from error
            if (
                response.status_code == 401
                and attempt == 0
                and _INVALID_TOKEN.search(response.headers.get("www-authenticate", ""))
            ):
                rejected_token = token
                await response.aclose()
                continue
            return response
        raise ReauthenticationRequired()

    async def _send(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        extra_headers: Mapping[str, str],
        *,
        count_request: bool = True,
    ) -> httpx.Response:
        if self.pool is not None:
            candidates = await self.pool.candidate_order()
            last_error: GatewayError | None = None
            for idx, account_id in enumerate(candidates):
                next_id = candidates[idx + 1] if idx + 1 < len(candidates) else None
                try:
                    response = await self._send_with_account(
                        account_id,
                        method,
                        url,
                        payload,
                        extra_headers,
                        count_request=count_request,
                    )
                except (OAuthRefusedError, ReauthenticationRequired) as error:
                    last_error = error
                    should_switch = await self.pool.record_account_failure(
                        account_id,
                        status_code=401,
                        error_code="reauth_required",
                        message=error.message,
                        headers={},
                        next_account_id=next_id,
                    )
                    if should_switch and next_id is not None:
                        continue
                    raise
                if response.is_success:
                    await self.pool.record_response_headers(
                        account_id,
                        response.headers,
                        succeeded=True,
                        count_request=count_request,
                    )
                    response.extensions["river_account_id"] = account_id
                    return response
                err = await self._parse_upstream_error(response)
                last_error = err
                should_switch = await self.pool.record_account_failure(
                    account_id,
                    status_code=err.status_code,
                    error_code=err.code,
                    message=err.message,
                    headers=response.headers,
                    next_account_id=next_id,
                )
                if should_switch and next_id is not None:
                    continue
                raise err
            assert last_error is not None
            raise last_error

        rejected_token: str | None = None
        for attempt in range(2):
            token = (
                await self.session.refresh_after(rejected_token)
                if attempt == 1 and rejected_token is not None
                else await self.session.access_token()
            )
            headers = {
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                "User-Agent": self.settings.user_agent,
                **extra_headers,
            }
            request = self.client.build_request(
                method,
                url,
                headers=headers,
                json=payload,
                timeout=httpx.Timeout(
                    self.settings.read_timeout,
                    connect=self.settings.connect_timeout,
                    write=max(self.settings.connect_timeout, 60.0),
                    pool=self.settings.connect_timeout,
                ),
            )
            try:
                response = await self.client.send(request, stream=True)
            except httpx.PoolTimeout as error:
                raise GatewayError(
                    "The local upstream connection pool is busy.",
                    status_code=503,
                    error_type="server_error",
                    code="gateway_busy",
                ) from error
            except httpx.TimeoutException as error:
                raise GatewayError(
                    "Timed out waiting for River.",
                    status_code=504,
                    error_type="api_timeout_error",
                    code="upstream_timeout",
                ) from error
            except httpx.RequestError as error:
                raise GatewayError(
                    f"Could not reach River: {error}",
                    status_code=502,
                    error_type="api_connection_error",
                    code="upstream_unavailable",
                ) from error
            if (
                response.status_code == 401
                and attempt == 0
                and _INVALID_TOKEN.search(response.headers.get("www-authenticate", ""))
            ):
                rejected_token = token
                await response.aclose()
                continue
            if response.is_success:
                return response
            raise await self._parse_upstream_error(response)
        raise ReauthenticationRequired()

    async def _parse_upstream_error(self, response: httpx.Response) -> UpstreamError:
        status = response.status_code
        headers = response.headers
        try:
            raw = await read_bounded_body(response, _MAX_ERROR_BODY)
        finally:
            await response.aclose()
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = None
        message, code = _extract_error(payload)
        if not message:
            text = raw.decode("utf-8", errors="replace").strip()
            message = text[:4096] or f"River returned HTTP {status}."
        if status < 400 or status > 599:
            status = 502
            message = (
                f"River returned an unexpected HTTP {response.status_code} redirect."
            )
            code = "unexpected_upstream_response"
        safe_headers: dict[str, str] = {}
        for name in ("retry-after", "x-river-request-id", "x-request-id"):
            value = headers.get(name)
            if value:
                safe_headers[name] = value
        if status == 401:
            hint = headers.get("www-authenticate")
            if hint:
                safe_headers["www-authenticate"] = hint
        error_type = "rate_limit_error" if status == 429 else "upstream_error"
        if status == 401:
            error_type = "authentication_error"
        return UpstreamError(
            message[:8192],
            status_code=status,
            code=code or f"upstream_http_{status}",
            error_type=error_type,
            headers=safe_headers,
        )


class ModelRegistry:
    def __init__(self, settings: Settings, upstream: UpstreamClient) -> None:
        self.settings = settings
        self.upstream = upstream
        self._models: dict[str, str] | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def owner_for(self, model: str) -> str:
        owners = await self._snapshot()
        owner = owners.get(model)
        if owner is None:
            owners = await self._refresh(force=True)
            owner = owners.get(model)
        if owner is None:
            raise GatewayError(
                f"The model {model!r} is not available to this River account.",
                status_code=404,
                error_type="invalid_request_error",
                code="model_not_found",
                param="model",
            )
        return owner

    async def _snapshot(self) -> dict[str, str]:
        if self._models is not None and time.monotonic() < self._expires_at:
            return self._models
        return await self._refresh(force=False)

    async def _refresh(self, *, force: bool) -> dict[str, str]:
        async with self._lock:
            if (
                not force
                and self._models is not None
                and time.monotonic() < self._expires_at
            ):
                return self._models
            models, _ = await self.upstream.list_models()
            owners = {
                str(item["id"]): str(item.get("owned_by") or "river")
                for item in models
                if isinstance(item.get("id"), str)
            }
            self._models = owners
            self._expires_at = time.monotonic() + self.settings.model_cache_ttl
            return owners
