from __future__ import annotations

import asyncio
import hmac
import json
import uuid
from collections.abc import AsyncIterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import __version__
from .accounts import AccountPool, SwitchStrategy
from .auth import OAuthSession, login_with_browser
from .canonical import ErrorEvent, Usage, UsageEvent, encode_chat_stream
from .config import Settings
from .errors import (
    GatewayError,
    UpstreamError,
    error_response,
    unauthorized,
)
from .translate import (
    accumulate,
    chat_request_for,
    collect_native_response,
    decode_stream,
    prepare_native_responses,
)
from .upstream import (
    ModelRegistry,
    UpstreamClient,
    request_id_from,
    wire_for_owner,
)


STATIC_DIR = Path(__file__).resolve().parent / "static"


@dataclass(slots=True)
class Runtime:
    settings: Settings
    session: OAuthSession
    pool: AccountPool
    upstream: UpstreamClient
    models: ModelRegistry
    http_client: httpx.AsyncClient
    login_task: asyncio.Task[Any] | None = field(default=None)
    login_url: str | None = field(default=None)
    login_label: str | None = field(default=None)
    login_error: str | None = field(default=None)
    login_sharing: dict[str, Any] | None = field(default=None)


class RequestIdMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = f"gw_{uuid.uuid4().hex}"
        state = scope.setdefault("state", {})
        state["gateway_request_id"] = request_id

        async def send_with_request_id(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["x-gateway-request-id"] = request_id
            await send(message)

        await self.app(scope, receive, send_with_request_id)


def _runtime(request: Request) -> Runtime:
    return request.app.state.runtime


def _gateway_key_valid(request: Request, settings: Settings) -> bool:
    expected = settings.gateway_api_key
    if expected is None:
        return True
    value = request.headers.get("authorization", "")
    scheme, separator, token = value.partition(" ")
    return bool(
        separator
        and scheme.lower() == "bearer"
        and hmac.compare_digest(token.strip(), expected)
    )


def _check_gateway_key(request: Request, settings: Settings) -> None:
    if not _gateway_key_valid(request, settings):
        raise unauthorized()


async def _json_object(request: Request, settings: Settings) -> dict[str, Any]:
    content_type = (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    )
    if content_type != "application/json" and not content_type.endswith("+json"):
        raise GatewayError(
            "Content-Type must be application/json.",
            status_code=415,
            error_type="invalid_request_error",
            code="unsupported_media_type",
        )
    length = request.headers.get("content-length")
    if length:
        try:
            content_length = int(length)
        except ValueError as error:
            raise GatewayError(
                "Invalid Content-Length header.", code="invalid_content_length"
            ) from error
        if content_length > settings.max_body_bytes:
            raise GatewayError(
                "Request body is too large.",
                status_code=413,
                error_type="invalid_request_error",
                code="request_too_large",
            )
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > settings.max_body_bytes:
            raise GatewayError(
                "Request body is too large.",
                status_code=413,
                error_type="invalid_request_error",
                code="request_too_large",
            )
    if not body:
        raise GatewayError("Request body must not be empty.", code="empty_request_body")
    try:
        value = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise GatewayError(
            "Request body is not valid JSON.", code="invalid_json"
        ) from error
    if not isinstance(value, dict):
        raise GatewayError("Request body must be a JSON object.", code="invalid_json")
    return value


def _validated_stream(payload: dict[str, Any]) -> bool:
    value = payload.get("stream", False)
    if not isinstance(value, bool):
        raise GatewayError(
            "stream must be a boolean.", code="invalid_stream", param="stream"
        )
    return value


def _upstream_error_headers(
    response: httpx.Response, request: Request
) -> dict[str, str]:
    headers: dict[str, str] = {}
    upstream_id = request_id_from(response.headers)
    if upstream_id:
        headers["x-river-request-id"] = upstream_id
    request_id = request.state.gateway_request_id
    headers["x-gateway-request-id"] = request_id
    retry_after = response.headers.get("retry-after")
    if retry_after:
        headers["retry-after"] = retry_after
    return headers


def _sse_headers(response: httpx.Response, request: Request) -> dict[str, str]:
    headers = _upstream_error_headers(response, request)
    headers["cache-control"] = "no-cache"
    headers["x-accel-buffering"] = "no"
    return headers


async def _safe_decode(wire: Any, response: httpx.Response) -> AsyncIterable[Any]:
    try:
        async for event in decode_stream(wire, response):
            yield event
    except httpx.TimeoutException:
        yield ErrorEvent("Timed out while reading River's stream.", "upstream_timeout")
    except httpx.RequestError as error:
        yield ErrorEvent(
            f"River stream was interrupted: {error}", "upstream_read_error"
        )


async def _consume(wire: Any, response: httpx.Response) -> Any:
    try:
        return await accumulate(_safe_decode(wire, response))
    finally:
        await response.aclose()


async def _response_body(response: httpx.Response) -> Any:
    try:
        return await response.aread()
    finally:
        await response.aclose()


async def health(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    return JSONResponse(
        {
            "status": "ok",
            "service": "river-pilot-gateway",
            "authenticated": runtime.pool.has_authenticated_account(),
        }
    )


def _wants_html(request: Request) -> bool:
    accept = request.headers.get("accept", "").lower()
    return "text/html" in accept


async def ui_index(request: Request) -> Response:
    index_file = STATIC_DIR / "index.html"
    if not index_file.is_file():
        raise GatewayError("Web UI assets are not available.", status_code=404, code="not_found")
    return FileResponse(index_file, headers={"cache-control": "no-cache"})


async def service_info(request: Request) -> Response:
    if _wants_html(request) and (STATIC_DIR / "index.html").is_file():
        return await ui_index(request)
    return JSONResponse(
        {
            "service": "river-pilot-gateway",
            "version": __version__,
            "endpoints": [
                "GET /ui",
                "GET /v1/models",
                "POST /v1/chat/completions",
                "POST /v1/responses",
                "GET /healthz",
                "GET /api/status",
            ],
        }
    )


async def api_status(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    key_required = runtime.settings.gateway_api_key is not None
    key_valid = _gateway_key_valid(request, runtime.settings)
    authenticated = runtime.pool.has_authenticated_account()
    payload: dict[str, Any] = {
        "service": "river-pilot-gateway",
        "version": __version__,
        "gateway_key_required": key_required,
        "gateway_key_valid": key_valid,
        "authenticated": authenticated,
    }
    if key_valid:
        login_in_progress = (
            runtime.login_task is not None and not runtime.login_task.done()
        )
        pool_snapshot = runtime.pool.snapshot()
        payload.update(
            {
                "oauth_base_url": runtime.settings.oauth_base_url,
                "device_name": runtime.settings.device_name,
                "default_max_tokens": runtime.settings.default_max_tokens,
                "model_cache_ttl": runtime.settings.model_cache_ttl,
                "login_in_progress": login_in_progress,
                "login_url": runtime.login_url if login_in_progress else None,
                "login_label": runtime.login_label if login_in_progress else None,
                "login_error": runtime.login_error,
                "login_sharing": runtime.login_sharing,
                "auto_share": runtime.settings.auto_share,
                "pool": pool_snapshot,
            }
        )
    return JSONResponse(payload)


async def api_accounts_list(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    return JSONResponse(runtime.pool.snapshot())


async def _start_oauth_login(
    runtime: Runtime, *, label: str | None = None
) -> JSONResponse:
    if runtime.login_task is not None and not runtime.login_task.done():
        return JSONResponse(
            {
                "status": "pending",
                "authorization_url": runtime.login_url,
                "label": runtime.login_label,
            }
        )

    runtime.login_error = None
    runtime.login_sharing = None
    runtime.login_url = None
    runtime.login_label = label.strip()[:64] if label and label.strip() else None
    loop = asyncio.get_running_loop()
    url_ready: asyncio.Future[str] = loop.create_future()

    def on_url(url: str) -> None:
        runtime.login_url = url
        if not url_ready.done():
            url_ready.set_result(url)

    async def run_login() -> None:
        try:
            tokens = await login_with_browser(
                runtime.settings,
                runtime.http_client,
                open_browser=False,
                on_url=on_url,
            )
            record = await runtime.pool.add_or_update_account(
                tokens, label=runtime.login_label, make_active=True
            )
            runtime.session.reload()
            if runtime.settings.auto_share:
                try:
                    sharing = await runtime.pool.enable_sharing(record.id)
                    runtime.login_sharing = sharing.as_dict()
                except Exception as share_error:  # noqa: BLE001 - login already succeeded
                    runtime.login_sharing = {
                        "ok": False,
                        "enabled": False,
                        "changed": False,
                        "offered": False,
                        "message": getattr(share_error, "message", str(share_error)),
                    }
            runtime.login_error = None
        except asyncio.CancelledError:
            raise
        except GatewayError as error:
            runtime.login_error = error.message
            if not url_ready.done():
                url_ready.set_exception(error)
        except Exception as error:  # pragma: no cover - defensive guard
            runtime.login_error = str(error)
            if not url_ready.done():
                url_ready.set_exception(error)
        finally:
            runtime.login_url = None
            runtime.login_label = None

    runtime.login_task = asyncio.create_task(run_login())
    try:
        auth_url = await asyncio.wait_for(url_ready, timeout=5.0)
    except TimeoutError as error:
        runtime.login_task.cancel()
        raise GatewayError(
            "Timed out preparing OAuth authorization URL.",
            status_code=504,
            code="oauth_start_timeout",
        ) from error
    return JSONResponse(
        {
            "status": "pending",
            "authorization_url": auth_url,
            "label": runtime.login_label,
        }
    )


async def api_auth_login(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    label: str | None = None
    try:
        raw = await request.body()
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("label"), str):
                label = data["label"]
    except (json.JSONDecodeError, UnicodeDecodeError):
        pass
    return await _start_oauth_login(runtime, label=label)


async def api_auth_logout(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    if runtime.login_task is not None and not runtime.login_task.done():
        runtime.login_task.cancel()
        try:
            await runtime.login_task
        except asyncio.CancelledError:
            pass
    snapshot = runtime.pool.snapshot()
    active_id = snapshot.get("active_account_id")
    if isinstance(active_id, str) and active_id:
        await runtime.pool.remove_account(active_id, revoke_remote=True)
    else:
        await runtime.session.revoke()
    runtime.login_error = None
    runtime.login_sharing = None
    return JSONResponse(
        {
            "status": "ok",
            "authenticated": runtime.pool.has_authenticated_account(),
            "pool": runtime.pool.snapshot(),
        }
    )


async def api_accounts_strategy(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    payload = await _json_object(request, runtime.settings)
    strategy = payload.get("strategy")
    if strategy not in {"priority", "round_robin"}:
        raise GatewayError(
            "strategy must be 'priority' or 'round_robin'.",
            code="invalid_strategy",
            param="strategy",
        )
    resolved: SwitchStrategy = strategy
    await runtime.pool.set_strategy(resolved)
    return JSONResponse(runtime.pool.snapshot())


async def api_account_activate(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    account_id = request.path_params["account_id"]
    await runtime.pool.set_active(account_id)
    return JSONResponse(runtime.pool.snapshot())


async def api_account_update(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    account_id = request.path_params["account_id"]
    payload = await _json_object(request, runtime.settings)
    label = payload.get("label") if isinstance(payload.get("label"), str) else None
    enabled = payload.get("enabled") if isinstance(payload.get("enabled"), bool) else None
    budget_requests = (
        int(payload["budget_requests"])
        if isinstance(payload.get("budget_requests"), (int, float))
        and not isinstance(payload.get("budget_requests"), bool)
        else None
    )
    budget_tokens = (
        int(payload["budget_tokens"])
        if isinstance(payload.get("budget_tokens"), (int, float))
        and not isinstance(payload.get("budget_tokens"), bool)
        else None
    )
    clear_budgets = payload.get("clear_budgets") is True
    reset_cooldown = payload.get("reset_cooldown") is True
    await runtime.pool.update_account(
        account_id,
        label=label,
        enabled=enabled,
        budget_requests=budget_requests,
        budget_tokens=budget_tokens,
        clear_budgets=clear_budgets,
        reset_cooldown=reset_cooldown,
    )
    return JSONResponse(runtime.pool.snapshot())


async def api_account_delete(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    account_id = request.path_params["account_id"]
    await runtime.pool.remove_account(account_id, revoke_remote=True)
    return JSONResponse(runtime.pool.snapshot())


async def api_account_refresh(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    account_id = request.path_params["account_id"]
    await runtime.upstream.probe_account(account_id)
    return JSONResponse(runtime.pool.snapshot())


async def api_account_enable_sharing(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    account_id = request.path_params["account_id"]
    result = await runtime.pool.enable_sharing(account_id)
    return JSONResponse(
        {
            "sharing": result.as_dict(),
            "pool": runtime.pool.snapshot(),
        }
    )


async def api_accounts_refresh_all(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    snap = runtime.pool.snapshot()
    enabled_ids = [acc["id"] for acc in snap["accounts"] if acc["enabled"]]
    if enabled_ids:
        await asyncio.gather(
            *(runtime.upstream.probe_account(acc_id) for acc_id in enabled_ids),
            return_exceptions=True,
        )
    return JSONResponse(runtime.pool.snapshot())


async def models(request: Request) -> JSONResponse:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    entries, headers = await runtime.upstream.list_models()
    response_headers: dict[str, str] = {}
    upstream_id = request_id_from(headers)
    if upstream_id:
        response_headers["x-river-request-id"] = upstream_id
    return JSONResponse(
        {"object": "list", "data": entries},
        headers=response_headers,
    )


async def chat_completions(request: Request) -> Response:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    payload = await _json_object(request, runtime.settings)
    requested_stream = _validated_stream(payload)
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise GatewayError("model is required.", code="missing_model", param="model")
    owner = await runtime.models.owner_for(model)
    wire = wire_for_owner(owner)
    upstream_payload = chat_request_for(
        wire,
        payload,
        owner=owner.lower(),
        default_max_tokens=runtime.settings.default_max_tokens,
        prompt_cache_key=runtime.settings.prompt_cache_key,
    )
    response = await runtime.upstream.post(wire, upstream_payload)
    content_type = response.headers.get("content-type", "").lower()
    if not content_type.startswith("text/event-stream"):
        body = await _response_body(response)
        raise UpstreamError(
            f"River returned a non-streaming response to a streaming request ({body[:200]!r}).",
            status_code=502,
            code="invalid_upstream_response",
        )
    account_id = response.extensions.get("river_account_id")
    if requested_stream:
        stream_options = payload.get("stream_options")
        include_usage = (
            isinstance(stream_options, dict)
            and stream_options.get("include_usage") is True
        )

        async def track_and_decode() -> AsyncIterable[Any]:
            merged = Usage()
            has_usage = False
            try:
                async for event in _safe_decode(wire, response):
                    if isinstance(event, UsageEvent):
                        merged.merge(event.usage)
                        has_usage = True
                    yield event
            finally:
                if has_usage and isinstance(account_id, str):
                    norm = merged.normalized()
                    await runtime.pool.record_usage(
                        account_id,
                        prompt_tokens=norm.input_tokens,
                        completion_tokens=norm.output_tokens,
                        total_tokens=norm.total_tokens,
                    )

        async def stream_body() -> AsyncIterable[bytes]:
            try:
                async for chunk in encode_chat_stream(
                    track_and_decode(),
                    requested_model=model,
                    include_usage=include_usage,
                ):
                    yield chunk
            finally:
                await response.aclose()

        return StreamingResponse(
            stream_body(),
            media_type="text/event-stream",
            headers=_sse_headers(response, request),
        )
    result = await _consume(wire, response)
    if result.error is not None:
        raise UpstreamError(
            result.error.message,
            status_code=502,
            code=result.error.code,
        )
    if isinstance(account_id, str):
        norm = result.usage.normalized()
        await runtime.pool.record_usage(
            account_id,
            prompt_tokens=norm.input_tokens,
            completion_tokens=norm.output_tokens,
            total_tokens=norm.total_tokens,
        )
    return JSONResponse(
        result.as_chat_completion(model),
        headers=_upstream_error_headers(response, request),
    )


async def responses(request: Request) -> Response:
    runtime = _runtime(request)
    _check_gateway_key(request, runtime.settings)
    payload = await _json_object(request, runtime.settings)
    requested_stream = _validated_stream(payload)
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise GatewayError("model is required.", code="missing_model", param="model")
    owner = await runtime.models.owner_for(model)
    wire = wire_for_owner(owner)
    if wire != "responses":
        raise GatewayError(
            f"The model {model!r} uses the {wire} provider protocol; "
            "use /v1/chat/completions for this model.",
            status_code=400,
            error_type="invalid_request_error",
            code="provider_protocol_mismatch",
            param="model",
        )
    upstream_payload = prepare_native_responses(payload, owner=owner.lower())
    response = await runtime.upstream.post("responses", upstream_payload)
    content_type = response.headers.get("content-type", "").lower()
    if not content_type.startswith("text/event-stream"):
        await response.aclose()
        raise UpstreamError(
            "River returned a non-streaming response to a streaming request.",
            status_code=502,
            code="invalid_upstream_response",
        )
    if requested_stream:

        async def stream_body() -> AsyncIterable[bytes]:
            try:
                async for chunk in response.aiter_bytes():
                    if chunk:
                        yield chunk
            finally:
                await response.aclose()

        return StreamingResponse(
            stream_body(),
            media_type="text/event-stream",
            headers=_sse_headers(response, request),
        )
    try:
        result = await collect_native_response(response)
    except httpx.TimeoutException as error:
        raise GatewayError(
            "Timed out while reading River's response.",
            status_code=504,
            error_type="api_timeout_error",
            code="upstream_timeout",
        ) from error
    except httpx.RequestError as error:
        raise UpstreamError(
            f"River response was interrupted: {error}",
            status_code=502,
            code="upstream_read_error",
        ) from error
    finally:
        await response.aclose()
    return JSONResponse(result, headers=_upstream_error_headers(response, request))


async def gateway_error(request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, GatewayError)
    return error_response(error)


async def http_error(request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, HTTPException)
    if error.status_code == 404:
        gateway = GatewayError(
            "The requested endpoint does not exist.", status_code=404, code="not_found"
        )
    elif error.status_code == 405:
        gateway = GatewayError(
            "The HTTP method is not allowed for this endpoint.",
            status_code=405,
            code="method_not_allowed",
        )
    else:
        gateway = GatewayError(
            str(error.detail), status_code=error.status_code, code="http_error"
        )
    return error_response(gateway)


def create_app(
    settings: Settings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Starlette:
    resolved = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterable[None]:
        client = httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            trust_env=resolved.trust_env,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
        session = OAuthSession(resolved, client)
        pool = AccountPool(resolved, client)
        upstream = UpstreamClient(resolved, client, session, pool=pool)
        runtime = Runtime(
            settings=resolved,
            session=session,
            pool=pool,
            upstream=upstream,
            models=ModelRegistry(resolved, upstream),
            http_client=client,
        )
        app.state.runtime = runtime
        try:
            yield
        finally:
            if runtime.login_task is not None and not runtime.login_task.done():
                runtime.login_task.cancel()
                try:
                    await runtime.login_task
                except asyncio.CancelledError:
                    pass
            await client.aclose()

    routes: list[Any] = [
        Route("/", service_info, methods=["GET"]),
        Route("/ui", ui_index, methods=["GET"]),
        Route("/healthz", health, methods=["GET"]),
        Route("/api/status", api_status, methods=["GET"]),
        Route("/api/auth/login", api_auth_login, methods=["POST"]),
        Route("/api/auth/logout", api_auth_logout, methods=["POST"]),
        Route("/api/accounts", api_accounts_list, methods=["GET"]),
        Route("/api/accounts/login", api_auth_login, methods=["POST"]),
        Route("/api/accounts/strategy", api_accounts_strategy, methods=["POST"]),
        Route("/api/accounts/refresh-all", api_accounts_refresh_all, methods=["POST"]),
        Route("/api/accounts/{account_id}/activate", api_account_activate, methods=["POST"]),
        Route("/api/accounts/{account_id}/refresh", api_account_refresh, methods=["POST"]),
        Route(
            "/api/accounts/{account_id}/sharing",
            api_account_enable_sharing,
            methods=["POST"],
        ),
        Route("/api/accounts/{account_id}", api_account_update, methods=["PATCH"]),
        Route("/api/accounts/{account_id}", api_account_delete, methods=["DELETE"]),
        Route("/v1/models", models, methods=["GET"]),
        Route("/v1/chat/completions", chat_completions, methods=["POST"]),
        Route("/v1/responses", responses, methods=["POST"]),
    ]
    if STATIC_DIR.is_dir():
        routes.append(Mount("/static", app=StaticFiles(directory=STATIC_DIR), name="static"))

    app = Starlette(
        routes=routes,
        middleware=[Middleware(RequestIdMiddleware)],
        lifespan=lifespan,
        exception_handlers={
            GatewayError: gateway_error,
            HTTPException: http_error,
        },
    )
    return app
