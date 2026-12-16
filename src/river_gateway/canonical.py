from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterable
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0

    def merge(self, other: Usage) -> None:
        self.input_tokens = max(self.input_tokens, other.input_tokens)
        self.output_tokens = max(self.output_tokens, other.output_tokens)
        self.cached_input_tokens = max(
            self.cached_input_tokens, other.cached_input_tokens
        )
        self.reasoning_tokens = max(self.reasoning_tokens, other.reasoning_tokens)
        self.total_tokens = max(self.total_tokens, other.total_tokens)

    def normalized(self) -> Usage:
        total = self.total_tokens or self.input_tokens + self.output_tokens
        return Usage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            total_tokens=total,
            cached_input_tokens=self.cached_input_tokens,
            reasoning_tokens=self.reasoning_tokens,
        )

    def as_chat(self) -> dict[str, Any]:
        usage = self.normalized()
        result: dict[str, Any] = {
            "prompt_tokens": usage.input_tokens,
            "completion_tokens": usage.output_tokens,
            "total_tokens": usage.total_tokens,
        }
        if usage.cached_input_tokens:
            result["prompt_tokens_details"] = {
                "cached_tokens": usage.cached_input_tokens
            }
        if usage.reasoning_tokens:
            result["completion_tokens_details"] = {
                "reasoning_tokens": usage.reasoning_tokens
            }
        return result


@dataclass(frozen=True, slots=True)
class StartEvent:
    response_id: str | None = None
    model: str | None = None
    created: int | None = None


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str


@dataclass(frozen=True, slots=True)
class ReasoningDelta:
    text: str


@dataclass(frozen=True, slots=True)
class ToolStart:
    key: str
    call_id: str
    name: str
    arguments: str = ""


@dataclass(frozen=True, slots=True)
class ToolArgumentsDelta:
    key: str
    arguments: str


@dataclass(frozen=True, slots=True)
class UsageEvent:
    usage: Usage


@dataclass(frozen=True, slots=True)
class FinishEvent:
    reason: str = "stop"


@dataclass(frozen=True, slots=True)
class ErrorEvent:
    message: str
    code: str = "upstream_stream_error"


@dataclass(frozen=True, slots=True)
class KeepaliveEvent:
    comment: str = " keepalive"


CanonicalEvent = (
    StartEvent
    | TextDelta
    | ReasoningDelta
    | ToolStart
    | ToolArgumentsDelta
    | UsageEvent
    | FinishEvent
    | ErrorEvent
    | KeepaliveEvent
)


@dataclass(slots=True)
class ToolCall:
    key: str
    call_id: str
    name: str
    arguments: str = ""


@dataclass(slots=True)
class StreamAccumulator:
    response_id: str | None = None
    model: str | None = None
    created: int | None = None
    text_parts: list[str] = field(default_factory=list)
    reasoning_parts: list[str] = field(default_factory=list)
    tools: dict[str, ToolCall] = field(default_factory=dict)
    usage: Usage = field(default_factory=Usage)
    finish_reason: str | None = None
    error: ErrorEvent | None = None

    def add(self, event: CanonicalEvent) -> None:
        if isinstance(event, StartEvent):
            self.response_id = event.response_id or self.response_id
            self.model = event.model or self.model
            self.created = event.created or self.created
        elif isinstance(event, TextDelta):
            self.text_parts.append(event.text)
        elif isinstance(event, ReasoningDelta):
            self.reasoning_parts.append(event.text)
        elif isinstance(event, ToolStart):
            tool = self.tools.setdefault(
                event.key, ToolCall(event.key, event.call_id, event.name)
            )
            tool.call_id = event.call_id or tool.call_id
            tool.name = event.name or tool.name
            if event.arguments:
                tool.arguments = event.arguments
        elif isinstance(event, ToolArgumentsDelta):
            tool = self.tools.setdefault(
                event.key, ToolCall(event.key, f"call_{len(self.tools)}", "")
            )
            tool.arguments += event.arguments
        elif isinstance(event, UsageEvent):
            self.usage.merge(event.usage)
        elif isinstance(event, FinishEvent):
            self.finish_reason = event.reason
        elif isinstance(event, ErrorEvent):
            self.error = event

    def as_chat_completion(self, requested_model: str) -> dict[str, Any]:
        text = "".join(self.text_parts)
        reasoning = "".join(self.reasoning_parts)
        tools = list(self.tools.values())
        message: dict[str, Any] = {
            "role": "assistant",
            "content": text if text else None,
        }
        if reasoning:
            message["reasoning_content"] = reasoning
        if tools:
            message["tool_calls"] = [
                {
                    "id": tool.call_id,
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "arguments": tool.arguments or "{}",
                    },
                }
                for tool in tools
            ]
        finish_reason = self.finish_reason or ("tool_calls" if tools else "stop")
        return {
            "id": self.response_id or f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": self.created or int(time.time()),
            "model": requested_model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": finish_reason,
                }
            ],
            "usage": self.usage.as_chat(),
        }


def _sse(payload: dict[str, Any] | str) -> bytes:
    if isinstance(payload, str):
        return f"data: {payload}\n\n".encode()
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"data: {encoded}\n\n".encode()


def _chunk(
    *,
    chunk_id: str,
    created: int,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }


async def encode_chat_stream(
    events: AsyncIterable[CanonicalEvent],
    *,
    requested_model: str,
    include_usage: bool,
) -> AsyncIterable[bytes]:
    chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    yield _sse(
        _chunk(
            chunk_id=chunk_id,
            created=created,
            model=requested_model,
            delta={"role": "assistant", "content": ""},
        )
    )
    indexes: dict[str, int] = {}
    pending_arguments: dict[str, str] = {}
    usage = Usage()
    saw_tools = False
    finished = False

    async for event in events:
        if isinstance(event, KeepaliveEvent):
            yield f":{event.comment}\n\n".encode()
        elif isinstance(event, TextDelta):
            if event.text:
                yield _sse(
                    _chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta={"content": event.text},
                    )
                )
        elif isinstance(event, ReasoningDelta):
            if event.text:
                yield _sse(
                    _chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta={"reasoning_content": event.text},
                    )
                )
        elif isinstance(event, ToolStart):
            index = indexes.setdefault(event.key, len(indexes))
            saw_tools = True
            function: dict[str, Any] = {"name": event.name}
            initial = event.arguments + pending_arguments.pop(event.key, "")
            if initial:
                function["arguments"] = initial
            yield _sse(
                _chunk(
                    chunk_id=chunk_id,
                    created=created,
                    model=requested_model,
                    delta={
                        "tool_calls": [
                            {
                                "index": index,
                                "id": event.call_id,
                                "type": "function",
                                "function": function,
                            }
                        ]
                    },
                )
            )
        elif isinstance(event, ToolArgumentsDelta):
            if event.key not in indexes:
                pending_arguments[event.key] = (
                    pending_arguments.get(event.key, "") + event.arguments
                )
                continue
            if event.arguments:
                yield _sse(
                    _chunk(
                        chunk_id=chunk_id,
                        created=created,
                        model=requested_model,
                        delta={
                            "tool_calls": [
                                {
                                    "index": indexes[event.key],
                                    "function": {"arguments": event.arguments},
                                }
                            ]
                        },
                    )
                )
        elif isinstance(event, UsageEvent):
            usage.merge(event.usage)
        elif isinstance(event, FinishEvent):
            reason = event.reason
            if saw_tools and reason == "stop":
                reason = "tool_calls"
            yield _sse(
                _chunk(
                    chunk_id=chunk_id,
                    created=created,
                    model=requested_model,
                    delta={},
                    finish_reason=reason,
                )
            )
            if include_usage:
                yield _sse(
                    {
                        "id": chunk_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": requested_model,
                        "choices": [],
                        "usage": usage.as_chat(),
                    }
                )
            yield _sse("[DONE]")
            finished = True
        elif isinstance(event, ErrorEvent):
            yield _sse(
                {
                    "error": {
                        "message": event.message,
                        "type": "upstream_error",
                        "param": None,
                        "code": event.code,
                    }
                }
            )
            yield _sse("[DONE]")
            finished = True
    if not finished:
        yield _sse(
            {
                "error": {
                    "message": "The upstream stream ended unexpectedly.",
                    "type": "upstream_error",
                    "param": None,
                    "code": "incomplete_upstream_stream",
                }
            }
        )
        yield _sse("[DONE]")
