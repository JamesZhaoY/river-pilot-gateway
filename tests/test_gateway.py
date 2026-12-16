from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from river_gateway.app import create_app
from river_gateway.auth import TokenSet, TokenStore
from river_gateway.config import Settings

LOCAL_KEY = "local-gateway-secret"


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def sse(events: list[dict[str, Any]], *, comments: bool = False) -> bytes:
    parts: list[str] = []
    if comments:
        parts.append(": waiting for River prefill\n\n")
    for event in events:
        kind = event.get("type") or event.get("event_type")
        if kind:
            parts.append(f"event: {kind}\n")
        parts.append(
            "data: "
            + json.dumps(event, ensure_ascii=False, separators=(",", ":"))
            + "\n\n"
        )
    return "".join(parts).encode()


def settings(tmp_path: Path) -> Settings:
    return Settings(
        token_file=tmp_path / "auth.json",
        gateway_api_key=LOCAL_KEY,
        read_timeout=5,
        connect_timeout=1,
    )


def save_token(tmp_path: Path, value: Settings, access: str = "old-access") -> None:
    TokenStore(value.token_file).save(
        TokenSet(
            access_token=access,
            refresh_token="old-refresh",
            expires_at=None,
            issuer=value.oauth_base_url,
            client_id=value.client_id,
        )
    )


@asynccontextmanager
async def gateway(value: Settings, handler):
    app = create_app(value, transport=httpx.MockTransport(handler))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway.test",
        ) as client,
    ):
        yield client


def data_events(body: bytes) -> list[Any]:
    result: list[Any] = []
    for line in body.decode().splitlines():
        if not line.startswith("data: "):
            continue
        raw = line[6:]
        result.append(raw if raw == "[DONE]" else json.loads(raw))
    return result


@pytest.mark.asyncio
async def test_models_requires_local_key_and_replaces_it_upstream(
    tmp_path: Path,
) -> None:
    value = settings(tmp_path)
    save_token(tmp_path, value)
    seen: list[httpx.Request] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers["authorization"] == "Bearer old-access"
        assert request.headers["user-agent"].startswith("river-local-gateway/")
        return httpx.Response(
            200,
            request=request,
            headers={"x-river-request-id": "req_models"},
            json={"object": "list", "data": [{"id": "kimi", "owned_by": "river"}]},
        )

    async with gateway(value, upstream) as client:
        denied = await client.get(
            "/v1/models", headers={"Authorization": "Bearer wrong"}
        )
        assert denied.status_code == 401
        assert denied.json()["error"]["code"] == "invalid_gateway_key"

        response = await client.get(
            "/v1/models", headers={"Authorization": f"Bearer {LOCAL_KEY}"}
        )
        assert response.status_code == 200
        assert response.json()["data"][0]["id"] == "kimi"
        assert response.headers["x-river-request-id"] == "req_models"
        assert response.headers["x-gateway-request-id"].startswith("gw_")
    assert len(seen) == 1
    assert seen[0].url.path == "/river-pilot/v1/models"


@pytest.mark.asyncio
async def test_chat_stream_converts_responses_reasoning_text_and_tools(
    tmp_path: Path,
) -> None:
    value = settings(tmp_path)
    save_token(tmp_path, value)
    captured: dict[str, Any] = {}

    upstream_events = [
        {
            "type": "response.created",
            "response": {"id": "resp_1", "model": "kimi", "created_at": 123},
        },
        {
            "type": "response.reasoning_text.delta",
            "item_id": "r1",
            "delta": "先想",
        },
        {
            "type": "response.output_text.delta",
            "item_id": "m1",
            "delta": "你好",
        },
        {
            "type": "response.output_item.added",
            "item_id": "fc1",
            "item": {
                "type": "function_call",
                "id": "fc1",
                "call_id": "call_1",
                "name": "weather",
                "arguments": "",
            },
        },
        {
            "type": "response.function_call_arguments.delta",
            "item_id": "fc1",
            "delta": '{"city":"上海"}',
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_1",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "total_tokens": 15,
                    "input_tokens_details": {"cached_tokens": 2},
                    "output_tokens_details": {"reasoning_tokens": 3},
                },
            },
        },
    ]
    encoded = sse(upstream_events, comments=True)
    chunks = [encoded[:17], encoded[17:71], encoded[71:]]

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                request=request,
                json={"data": [{"id": "kimi", "owned_by": "river"}]},
            )
        captured["json"] = json.loads(request.content)
        captured["path"] = request.url.path
        return httpx.Response(
            200,
            request=request,
            headers={
                "content-type": "text/event-stream",
                "x-river-request-id": "req_chat",
            },
            stream=ChunkStream(chunks),
        )

    payload = {
        "model": "kimi",
        "stream": True,
        "stream_options": {"include_usage": True},
        "reasoning_effort": "high",
        "messages": [
            {"role": "system", "content": "You are concise."},
            {"role": "developer", "content": "Use tools."},
            {"role": "user", "content": "天气？"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "weather",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
    }
    async with gateway(value, upstream) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {LOCAL_KEY}"},
            json=payload,
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert b": waiting for River prefill\n\n" in response.content
        events = data_events(response.content)

    assert captured["path"] == "/river-pilot/v1/responses"
    sent = captured["json"]
    assert sent["instructions"] == "You are concise."
    assert sent["input"][0]["role"] == "user"
    assert sent["input"][0]["content"][0]["text"] == "Use tools."
    assert sent["reasoning"] == {"effort": "high", "summary": "auto"}
    assert sent["tools"][0]["name"] == "weather"
    assert sent["stream"] is True and sent["store"] is False

    assert events[0]["choices"][0]["delta"]["role"] == "assistant"
    deltas = [
        event["choices"][0]["delta"]
        for event in events
        if isinstance(event, dict) and event.get("choices")
    ]
    assert any(delta.get("reasoning_content") == "先想" for delta in deltas)
    assert any(delta.get("content") == "你好" for delta in deltas)
    assert any(
        delta.get("tool_calls", [{}])[0].get("function", {}).get("name") == "weather"
        for delta in deltas
    )
    usage_event = next(
        event for event in events if isinstance(event, dict) and "usage" in event
    )
    assert usage_event["usage"]["prompt_tokens"] == 10
    assert usage_event["usage"]["completion_tokens"] == 5
    assert events[-1] == "[DONE]"


@pytest.mark.asyncio
async def test_nonstream_chat_aggregates_tool_calls_and_usage(tmp_path: Path) -> None:
    value = settings(tmp_path)
    save_token(tmp_path, value)
    body = sse(
        [
            {
                "type": "response.output_item.added",
                "item_id": "fc1",
                "item": {
                    "type": "function_call",
                    "call_id": "call_a",
                    "name": "lookup",
                    "arguments": "",
                },
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc1",
                "delta": '{"q":"river"}',
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_tool",
                    "usage": {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7},
                },
            },
        ]
    )

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                request=request,
                json={"data": [{"id": "kimi", "owned_by": "river"}]},
            )
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream([body]),
        )

    async with gateway(value, upstream) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {LOCAL_KEY}"},
            json={"model": "kimi", "messages": [{"role": "user", "content": "go"}]},
        )
    assert response.status_code == 200
    result = response.json()
    assert result["object"] == "chat.completion"
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    assert result["choices"][0]["message"]["tool_calls"][0]["function"] == {
        "name": "lookup",
        "arguments": '{"q":"river"}',
    }
    assert result["usage"]["total_tokens"] == 7


@pytest.mark.asyncio
async def test_chat_routes_anthropic_messages_protocol(tmp_path: Path) -> None:
    value = settings(tmp_path)
    save_token(tmp_path, value)
    captured: dict[str, Any] = {}
    events = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "usage": {"input_tokens": 8, "output_tokens": 0},
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "think"},
        },
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "answer"},
        },
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "search",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {"type": "input_json_delta", "partial_json": '{"q":"x"}'},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 6},
        },
        {"type": "message_stop"},
    ]

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                request=request,
                json={"data": [{"id": "claude", "owned_by": "anthropic"}]},
            )
        captured["path"] = request.url.path
        captured["headers"] = request.headers
        captured["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream([sse(events)]),
        )

    async with gateway(value, upstream) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {LOCAL_KEY}"},
            json={
                "model": "claude",
                "stream": True,
                "messages": [
                    {"role": "system", "content": "system"},
                    {"role": "user", "content": "question"},
                ],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "search",
                            "parameters": {"type": "object"},
                        },
                    }
                ],
            },
        )
        events_out = data_events(response.content)
    assert captured["path"] == "/river-pilot/v1/messages"
    assert captured["headers"]["anthropic-version"] == "2023-06-01"
    assert captured["json"]["max_tokens"] == 8192
    assert captured["json"]["thinking"]["type"] == "adaptive"
    assert captured["json"]["tools"][0]["input_schema"] == {"type": "object"}
    deltas = [
        event["choices"][0]["delta"]
        for event in events_out
        if isinstance(event, dict) and event.get("choices")
    ]
    assert any(delta.get("reasoning_content") == "think" for delta in deltas)
    assert any(delta.get("content") == "answer" for delta in deltas)
    assert any(
        delta.get("tool_calls", [{}])[0].get("id") == "toolu_1" for delta in deltas
    )
    assert events_out[-1] == "[DONE]"


@pytest.mark.asyncio
async def test_chat_routes_gemini_interactions_protocol(tmp_path: Path) -> None:
    value = settings(tmp_path)
    save_token(tmp_path, value)
    captured: dict[str, Any] = {}
    events = [
        {"event_type": "interaction.created", "interaction": {"id": "int_1"}},
        {
            "event_type": "step.start",
            "index": 0,
            "step": {"type": "thought", "summary": []},
        },
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {
                "type": "thought_summary",
                "content": {"type": "text", "text": "plan"},
            },
        },
        {
            "event_type": "step.start",
            "index": 1,
            "step": {"type": "model_output", "content": []},
        },
        {
            "event_type": "step.delta",
            "index": 1,
            "delta": {"type": "text", "text": "done"},
        },
        {
            "event_type": "step.start",
            "index": 2,
            "step": {
                "type": "function_call",
                "id": "call_g",
                "name": "search",
                "arguments": {},
            },
        },
        {
            "event_type": "step.delta",
            "index": 2,
            "delta": {"type": "arguments_delta", "arguments": '{"q":"a"}'},
        },
        {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "int_1",
                "status": "requires_action",
                "usage": {
                    "total_input_tokens": 7,
                    "total_tool_use_tokens": 1,
                    "total_output_tokens": 5,
                    "total_thought_tokens": 2,
                    "total_tokens": 15,
                },
            },
        },
    ]

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                request=request,
                json={"data": [{"id": "gemini-4-neon", "owned_by": "gemini"}]},
            )
        captured["path"] = request.url.path
        captured["headers"] = request.headers
        captured["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream([sse(events)]),
        )

    async with gateway(value, upstream) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {LOCAL_KEY}"},
            json={
                "model": "gemini-4-neon",
                "stream": True,
                "messages": [
                    {"role": "user", "content": "go"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_prev",
                                "type": "function",
                                "function": {"name": "search", "arguments": "{}"},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_prev", "content": "ok"},
                    {"role": "user", "content": "next"},
                ],
                "reasoning_effort": "max",
            },
        )
        events_out = data_events(response.content)
    assert captured["path"] == "/river-pilot/v1beta/interactions"
    assert captured["headers"]["api-revision"] == "2026-05-20"
    sent = captured["json"]
    assert sent["generation_config"] == {
        "thinking_summaries": "auto",
        "thinking_level": "high",
    }
    assert any(
        step.get("signature") == "skip_thought_signature_validator"
        for step in sent["input"]
    )
    assert any(
        step.get("type") == "function_result" and step.get("name") == "search"
        for step in sent["input"]
    )
    deltas = [
        event["choices"][0]["delta"]
        for event in events_out
        if isinstance(event, dict) and event.get("choices")
    ]
    assert any(delta.get("reasoning_content") == "plan" for delta in deltas)
    assert any(delta.get("content") == "done" for delta in deltas)


@pytest.mark.asyncio
async def test_native_responses_stream_is_preserved_and_developer_role_is_adapted(
    tmp_path: Path,
) -> None:
    value = settings(tmp_path)
    save_token(tmp_path, value)
    captured: dict[str, Any] = {}
    upstream_body = sse(
        [
            {
                "type": "response.created",
                "response": {"id": "resp_native", "status": "in_progress"},
            },
            {
                "type": "response.output_text.delta",
                "item_id": "m1",
                "delta": "ok",
            },
            {
                "type": "response.completed",
                "response": {"id": "resp_native", "status": "completed", "output": []},
            },
        ],
        comments=True,
    )

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                request=request,
                json={"data": [{"id": "kimi", "owned_by": "river"}]},
            )
        captured["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream([upstream_body[:33], upstream_body[33:]]),
        )

    async with gateway(value, upstream) as client:
        streamed = await client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {LOCAL_KEY}"},
            json={
                "model": "kimi",
                "stream": True,
                "store": True,
                "input": [
                    {
                        "type": "message",
                        "role": "developer",
                        "content": [{"type": "input_text", "text": "rules"}],
                    },
                    {"role": "user", "content": "hi"},
                ],
            },
        )
        assert streamed.status_code == 200
        assert b": waiting for River prefill" in streamed.content
        assert streamed.content == upstream_body
        assert captured["json"]["store"] is False
        assert captured["json"]["input"][0]["role"] == "user"

    async def aggregate_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                request=request,
                json={"data": [{"id": "kimi", "owned_by": "river"}]},
            )
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream(
                [
                    sse(
                        [
                            {
                                "type": "response.output_item.done",
                                "item": {
                                    "type": "message",
                                    "id": "m1",
                                    "content": [{"type": "output_text", "text": "ok"}],
                                },
                            },
                            {
                                "type": "response.completed",
                                "response": {
                                    "id": "resp_native",
                                    "status": "completed",
                                    "output": [],
                                },
                            },
                        ]
                    )
                ]
            ),
        )

    async with gateway(value, aggregate_handler) as client:
        result = await client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {LOCAL_KEY}"},
            json={"model": "kimi", "input": "hi"},
        )
    assert result.status_code == 200
    assert result.json()["output"][0]["content"][0]["text"] == "ok"


@pytest.mark.asyncio
async def test_invalid_token_refreshes_and_retries_once(tmp_path: Path) -> None:
    value = settings(tmp_path)
    save_token(tmp_path, value, "expired-access")
    calls = {"models": 0, "token": 0}

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            calls["token"] += 1
            form = httpx.QueryParams(request.content.decode())
            assert form["grant_type"] == "refresh_token"
            assert form["refresh_token"] == "old-refresh"
            assert form["device_name"]
            return httpx.Response(
                200,
                request=request,
                json={
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            )
        if request.url.path.endswith("/models"):
            calls["models"] += 1
            if request.headers["authorization"] == "Bearer expired-access":
                return httpx.Response(
                    401,
                    request=request,
                    headers={"www-authenticate": 'Bearer error="invalid_token"'},
                    json={"error": {"code": "invalid_token", "message": "expired"}},
                )
            assert request.headers["authorization"] == "Bearer new-access"
            return httpx.Response(
                200,
                request=request,
                json={"data": [{"id": "kimi", "owned_by": "river"}]},
            )
        raise AssertionError(request.url)

    async with gateway(value, upstream) as client:
        response = await client.get(
            "/v1/models", headers={"Authorization": f"Bearer {LOCAL_KEY}"}
        )
    assert response.status_code == 200
    assert calls == {"models": 2, "token": 1}
    saved = TokenStore(value.token_file).load(value)
    assert saved is not None
    assert saved.access_token == "new-access"
    assert saved.refresh_token == "new-refresh"


@pytest.mark.asyncio
async def test_server_gate_errors_are_preserved(tmp_path: Path) -> None:
    value = settings(tmp_path)
    save_token(tmp_path, value)

    async def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                request=request,
                json={"data": [{"id": "kimi", "owned_by": "river"}]},
            )
        return httpx.Response(
            403,
            request=request,
            headers={"x-river-request-id": "req_gate"},
            json={
                "error": {"code": "sharing_required", "message": "Enable sharing first"}
            },
        )

    async with gateway(value, upstream) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {LOCAL_KEY}"},
            json={
                "model": "kimi",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "sharing_required"
    assert response.headers["x-river-request-id"] == "req_gate"


@pytest.mark.asyncio
async def test_chat_rejects_models_using_another_native_protocol(
    tmp_path: Path,
) -> None:
    value = settings(tmp_path)
    save_token(tmp_path, value)

    async def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={"data": [{"id": "claude", "owned_by": "anthropic"}]},
        )

    async with gateway(value, upstream) as client:
        response = await client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {LOCAL_KEY}"},
            json={"model": "claude", "input": "hi"},
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "provider_protocol_mismatch"
