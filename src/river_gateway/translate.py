from __future__ import annotations

import json
from collections.abc import AsyncIterable
from typing import Any

import httpx

from .canonical import (
    CanonicalEvent,
    ErrorEvent,
    FinishEvent,
    KeepaliveEvent,
    ReasoningDelta,
    StartEvent,
    StreamAccumulator,
    TextDelta,
    ToolArgumentsDelta,
    ToolStart,
    Usage,
    UsageEvent,
)
from .errors import GatewayError, UpstreamError
from .sse import iter_sse
from .upstream import Wire


def _invalid(message: str, param: str | None = None) -> GatewayError:
    return GatewayError(
        message,
        status_code=400,
        error_type="invalid_request_error",
        code="unsupported_parameter",
        param=param,
    )


def _as_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return json.dumps(content, ensure_ascii=False, separators=(",", ":"))


def _image_url_part(value: Any) -> tuple[str, str | None]:
    if isinstance(value, str):
        return value, None
    if isinstance(value, dict) and isinstance(value.get("url"), str):
        detail = value.get("detail")
        return value["url"], detail if isinstance(detail, str) else None
    raise _invalid("image_url.url must be a string.", "messages")


def _responses_parts(content: Any, *, assistant: bool) -> list[dict[str, Any]]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "output_text" if assistant else "input_text", "text": content}]
    if not isinstance(content, list):
        raise _invalid("Message content must be a string or an array.", "messages")
    result: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            result.append(
                {"type": "output_text" if assistant else "input_text", "text": part}
            )
            continue
        if not isinstance(part, dict):
            raise _invalid("Message content contains an invalid part.", "messages")
        kind = part.get("type")
        if kind == "text":
            text = part.get("text")
            if not isinstance(text, str):
                raise _invalid("Text content must contain a string.", "messages")
            result.append(
                {"type": "output_text" if assistant else "input_text", "text": text}
            )
        elif kind == "image_url" and not assistant:
            url, detail = _image_url_part(part.get("image_url"))
            image: dict[str, Any] = {"type": "input_image", "image_url": url}
            if detail:
                image["detail"] = detail
            result.append(image)
        elif (kind == "input_text" and not assistant) or (
            kind == "output_text" and assistant
        ):
            result.append(part)
        else:
            raise _invalid(f"Chat content type {kind!r} is not supported.", "messages")
    return result


def _responses_tools(tools: Any) -> list[dict[str, Any]]:
    if tools is None:
        return []
    if not isinstance(tools, list):
        raise _invalid("tools must be an array.", "tools")
    mapped: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise _invalid("Only function tools are supported.", "tools")
        function = tool.get("function")
        if not isinstance(function, dict) or not isinstance(function.get("name"), str):
            raise _invalid("A function tool must have a name.", "tools")
        item: dict[str, Any] = {
            "type": "function",
            "name": function["name"],
            "parameters": function.get("parameters")
            or {"type": "object", "properties": {}},
        }
        if isinstance(function.get("description"), str):
            item["description"] = function["description"]
        if isinstance(function.get("strict"), bool):
            item["strict"] = function["strict"]
        mapped.append(item)
    return mapped


def _responses_tool_choice(choice: Any) -> Any:
    if choice is None or choice in {"auto", "none", "required"}:
        return choice
    if (
        isinstance(choice, dict)
        and choice.get("type") == "function"
        and isinstance(choice.get("function"), dict)
        and isinstance(choice["function"].get("name"), str)
    ):
        return {"type": "function", "name": choice["function"]["name"]}
    raise _invalid("Unsupported tool_choice value.", "tool_choice")


def chat_to_responses(
    payload: dict[str, Any],
    *,
    owner: str,
    default_max_tokens: int,
    prompt_cache_key: str | None = None,
) -> dict[str, Any]:
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise _invalid("model is required.", "model")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise _invalid("messages must be a non-empty array.", "messages")
    if payload.get("n", 1) != 1:
        raise _invalid("Only n=1 is supported.", "n")
    if payload.get("logprobs"):
        raise _invalid("logprobs is not supported.", "logprobs")
    if payload.get("modalities") not in (None, ["text"], ("text",)):
        raise _invalid("Only text output is supported.", "modalities")

    instructions: list[str] = []
    input_items: list[dict[str, Any]] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        if not isinstance(message, dict):
            raise _invalid("Each message must be an object.", "messages")
        if message.get("role") != "system":
            break
        instructions.append(_as_text(message.get("content")))
        index += 1

    generated_call = 0
    for message in messages[index:]:
        if not isinstance(message, dict):
            raise _invalid("Each message must be an object.", "messages")
        role = message.get("role")
        if role in {"system", "developer"}:
            effective_role = "user" if owner == "river" else "developer"
            input_items.append(
                {
                    "type": "message",
                    "role": effective_role,
                    "content": _responses_parts(
                        message.get("content"), assistant=False
                    ),
                }
            )
        elif role == "user":
            input_items.append(
                {
                    "type": "message",
                    "role": "user",
                    "content": _responses_parts(
                        message.get("content"), assistant=False
                    ),
                }
            )
        elif role == "assistant":
            parts = _responses_parts(message.get("content"), assistant=True)
            if parts:
                input_items.append(
                    {"type": "message", "role": "assistant", "content": parts}
                )
            tool_calls = message.get("tool_calls") or []
            if not isinstance(tool_calls, list):
                raise _invalid("assistant.tool_calls must be an array.", "messages")
            for call in tool_calls:
                if not isinstance(call, dict):
                    raise _invalid("Invalid assistant tool call.", "messages")
                function = call.get("function")
                if not isinstance(function, dict) or not isinstance(
                    function.get("name"), str
                ):
                    raise _invalid("A tool call must have a function name.", "messages")
                call_id = call.get("id")
                if not isinstance(call_id, str) or not call_id:
                    generated_call += 1
                    call_id = f"call_{generated_call}"
                arguments = function.get("arguments", "{}")
                if not isinstance(arguments, str):
                    arguments = json.dumps(
                        arguments, ensure_ascii=False, separators=(",", ":")
                    )
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": call_id,
                        "name": function["name"],
                        "arguments": arguments,
                    }
                )
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                raise _invalid("Tool messages require tool_call_id.", "messages")
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": _as_text(message.get("content")),
                }
            )
        else:
            raise _invalid(f"Unsupported message role {role!r}.", "messages")

    request: dict[str, Any] = {
        "model": model,
        "input": input_items,
        "stream": True,
        "store": False,
        "include": ["reasoning.encrypted_content"],
    }
    if instructions:
        request["instructions"] = "\n\n".join(part for part in instructions if part)
    if "max_completion_tokens" in payload:
        request["max_output_tokens"] = payload["max_completion_tokens"]
    elif "max_tokens" in payload:
        request["max_output_tokens"] = payload["max_tokens"]
    for name in (
        "temperature",
        "top_p",
        "parallel_tool_calls",
        "metadata",
        "prompt_cache_key",
    ):
        if name in payload and payload[name] is not None:
            request[name] = payload[name]
    if "prompt_cache_key" not in request and prompt_cache_key:
        request["prompt_cache_key"] = prompt_cache_key
    tools = _responses_tools(payload.get("tools"))
    if tools:
        request["tools"] = tools
    if "tool_choice" in payload and payload["tool_choice"] is not None:
        request["tool_choice"] = _responses_tool_choice(payload["tool_choice"])
    effort = payload.get("reasoning_effort")
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict):
        request["reasoning"] = {
            **reasoning,
            "summary": reasoning.get("summary", "auto"),
        }
    elif isinstance(effort, str) and effort:
        request["reasoning"] = {"effort": effort, "summary": "auto"}
    response_format = payload.get("response_format")
    if isinstance(response_format, dict):
        kind = response_format.get("type")
        if kind == "json_object":
            request["text"] = {"format": {"type": "json_object"}}
        elif kind == "json_schema" and isinstance(
            response_format.get("json_schema"), dict
        ):
            schema = response_format["json_schema"]
            format_value: dict[str, Any] = {
                "type": "json_schema",
                "name": schema.get("name", "response"),
                "schema": schema.get("schema", {}),
            }
            if isinstance(schema.get("strict"), bool):
                format_value["strict"] = schema["strict"]
            request["text"] = {"format": format_value}
        elif kind not in {None, "text"}:
            raise _invalid("Unsupported response_format.", "response_format")
    return request


def _message_blocks(content: Any, *, role: str) -> list[dict[str, Any]]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        raise _invalid("Message content must be a string or an array.", "messages")
    blocks: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            blocks.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            raise _invalid("Invalid message content part.", "messages")
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            blocks.append({"type": "text", "text": part["text"]})
        elif part.get("type") == "image_url" and role == "user":
            url, _ = _image_url_part(part.get("image_url"))
            if url.startswith("data:"):
                prefix, separator, data = url.partition(";base64,")
                if not separator or not prefix.startswith("data:"):
                    raise _invalid(
                        "Image data URLs must be base64 encoded.", "messages"
                    )
                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": prefix[5:],
                            "data": data,
                        },
                    }
                )
            else:
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
        else:
            raise _invalid(
                f"Content part {part.get('type')!r} is not supported.", "messages"
            )
    return blocks


def _arguments_object(arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    if not isinstance(arguments, str):
        raise _invalid("Tool call arguments must be JSON text.", "messages")
    try:
        value = json.loads(arguments or "{}")
    except json.JSONDecodeError as error:
        raise _invalid("Tool call arguments are not valid JSON.", "messages") from error
    if not isinstance(value, dict):
        raise _invalid("Tool call arguments must decode to an object.", "messages")
    return value


def chat_to_messages(
    payload: dict[str, Any], *, default_max_tokens: int
) -> dict[str, Any]:
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise _invalid("model is required.", "model")
    incoming = payload.get("messages")
    if not isinstance(incoming, list) or not incoming:
        raise _invalid("messages must be a non-empty array.", "messages")
    if payload.get("n", 1) != 1:
        raise _invalid("Only n=1 is supported.", "n")
    if payload.get("logprobs"):
        raise _invalid("logprobs is not supported.", "logprobs")
    if payload.get("modalities") not in (None, ["text"], ("text",)):
        raise _invalid("Only text output is supported.", "modalities")

    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []
    call_names: dict[str, str] = {}

    def append_message(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})

    for message in incoming:
        if not isinstance(message, dict):
            raise _invalid("Each message must be an object.", "messages")
        role = message.get("role")
        if role in {"system", "developer"}:
            system_parts.append(_as_text(message.get("content")))
        elif role == "user":
            append_message("user", _message_blocks(message.get("content"), role="user"))
        elif role == "assistant":
            blocks = _message_blocks(message.get("content"), role="assistant")
            tool_calls = message.get("tool_calls") or []
            if not isinstance(tool_calls, list):
                raise _invalid("assistant.tool_calls must be an array.", "messages")
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    raise _invalid("Invalid assistant tool call.", "messages")
                function = tool_call.get("function")
                if not isinstance(function, dict) or not isinstance(
                    function.get("name"), str
                ):
                    raise _invalid("A tool call must have a function name.", "messages")
                call_id = tool_call.get("id")
                if not isinstance(call_id, str) or not call_id:
                    call_id = f"call_{len(call_names) + 1}"
                call_names[call_id] = function["name"]
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call_id,
                        "name": function["name"],
                        "input": _arguments_object(function.get("arguments", "{}")),
                    }
                )
            append_message("assistant", blocks)
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                raise _invalid("Tool messages require tool_call_id.", "messages")
            append_message(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": _as_text(message.get("content")),
                    }
                ],
            )
        else:
            raise _invalid(f"Unsupported message role {role!r}.", "messages")
    if not messages:
        raise _invalid("At least one non-system message is required.", "messages")

    system = "\n\n".join(part for part in system_parts if part)
    response_format = payload.get("response_format")
    if isinstance(response_format, dict) and response_format.get("type") != "text":
        format_instruction = (
            "Return only a JSON value that satisfies the requested response format. "
            + json.dumps(response_format, ensure_ascii=False, separators=(",", ":"))
        )
        system = "\n\n".join(part for part in (system, format_instruction) if part)

    max_tokens = payload.get("max_completion_tokens", payload.get("max_tokens"))
    if max_tokens is None:
        max_tokens = default_max_tokens
    if not isinstance(max_tokens, int) or max_tokens <= 0:
        raise _invalid("max_tokens must be a positive integer.", "max_tokens")
    request: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": messages,
        "stream": True,
        "thinking": {"type": "adaptive", "display": "summarized"},
    }
    tools = _responses_tools(payload.get("tools"))
    if tools:
        request["tools"] = [
            {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "input_schema": tool["parameters"],
            }
            for tool in tools
        ]
    choice = payload.get("tool_choice")
    if choice is not None:
        mapped = _responses_tool_choice(choice)
        if mapped == "auto":
            request["tool_choice"] = {"type": "auto"}
        elif mapped == "none":
            request["tool_choice"] = {"type": "none"}
        elif mapped == "required":
            request["tool_choice"] = {"type": "any"}
        elif isinstance(mapped, dict):
            request["tool_choice"] = {"type": "tool", "name": mapped["name"]}
    if isinstance(payload.get("temperature"), (int, float)):
        request["temperature"] = payload["temperature"]
    if isinstance(payload.get("top_p"), (int, float)):
        request["top_p"] = payload["top_p"]
    effort = payload.get("reasoning_effort")
    if isinstance(effort, str) and effort:
        request["output_config"] = {"effort": effort}
    stop = payload.get("stop")
    if isinstance(stop, str):
        request["stop_sequences"] = [stop]
    elif isinstance(stop, list) and all(isinstance(item, str) for item in stop):
        request["stop_sequences"] = stop
    return request


def _interactions_content(role: str, content: Any) -> list[dict[str, Any]]:
    blocks = _message_blocks(content, role=role)
    result: list[dict[str, Any]] = []
    for block in blocks:
        if block["type"] == "text":
            result.append(block)
        elif block["type"] == "image":
            source = block["source"]
            if source["type"] == "base64":
                result.append(
                    {
                        "type": "image",
                        "mime_type": source["media_type"],
                        "data": source["data"],
                    }
                )
            else:
                result.append({"type": "image", "uri": source["url"]})
    return result


def chat_to_interactions(
    payload: dict[str, Any], *, default_max_tokens: int
) -> dict[str, Any]:
    del default_max_tokens
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise _invalid("model is required.", "model")
    incoming = payload.get("messages")
    if not isinstance(incoming, list) or not incoming:
        raise _invalid("messages must be a non-empty array.", "messages")
    if payload.get("n", 1) != 1:
        raise _invalid("Only n=1 is supported.", "n")
    response_format = payload.get("response_format")
    if isinstance(response_format, dict) and response_format.get("type") not in {
        None,
        "text",
    }:
        raise _invalid(
            "Interactions currently supports text output only.", "response_format"
        )
    choice = payload.get("tool_choice")
    if choice not in {None, "auto", "none"}:
        raise _invalid(
            "Only tool_choice auto or none is supported for Gemini.", "tool_choice"
        )

    system_parts: list[str] = []
    steps: list[dict[str, Any]] = []
    call_names: dict[str, str] = {}
    tools = _responses_tools(payload.get("tools"))
    if choice == "none":
        tools = []

    for message in incoming:
        if not isinstance(message, dict):
            raise _invalid("Each message must be an object.", "messages")
        role = message.get("role")
        if role in {"system", "developer"}:
            system_parts.append(_as_text(message.get("content")))
        elif role == "user":
            content = _interactions_content("user", message.get("content"))
            if content:
                steps.append({"type": "user_input", "content": content})
        elif role == "assistant":
            content = _interactions_content("assistant", message.get("content"))
            if content:
                steps.append({"type": "model_output", "content": content})
            tool_calls = message.get("tool_calls") or []
            if not isinstance(tool_calls, list):
                raise _invalid("assistant.tool_calls must be an array.", "messages")
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    raise _invalid("Invalid assistant tool call.", "messages")
                function = tool_call.get("function")
                if not isinstance(function, dict) or not isinstance(
                    function.get("name"), str
                ):
                    raise _invalid("A tool call must have a function name.", "messages")
                call_id = tool_call.get("id")
                if not isinstance(call_id, str) or not call_id:
                    call_id = f"call_{len(call_names) + 1}"
                call_names[call_id] = function["name"]
                if not steps or steps[-1].get("type") != "function_call":
                    steps.append(
                        {
                            "type": "thought",
                            "signature": "skip_thought_signature_validator",
                        }
                    )
                steps.append(
                    {
                        "type": "function_call",
                        "id": call_id,
                        "name": function["name"],
                        "arguments": _arguments_object(function.get("arguments", "{}")),
                    }
                )
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                raise _invalid("Tool messages require tool_call_id.", "messages")
            if call_id not in call_names:
                raise _invalid(
                    "Gemini tool results must follow the matching assistant tool call.",
                    "messages",
                )
            steps.append(
                {
                    "type": "function_result",
                    "call_id": call_id,
                    "name": call_names[call_id],
                    "result": _as_text(message.get("content")),
                    "is_error": False,
                }
            )
        else:
            raise _invalid(f"Unsupported message role {role!r}.", "messages")
    if not steps:
        raise _invalid("At least one non-system message is required.", "messages")
    if steps[-1]["type"] in {"model_output", "thought"}:
        steps.append(
            {
                "type": "user_input",
                "content": [
                    {
                        "type": "text",
                        "text": "Continue from the conversation above. If no further output is needed, end your turn.",
                    }
                ],
            }
        )
    generation_config: dict[str, Any] = {"thinking_summaries": "auto"}
    effort = payload.get("reasoning_effort")
    if isinstance(effort, str) and effort:
        level = "high" if effort == "max" else effort
        if level not in {"minimal", "low", "medium", "high", "xhigh"}:
            raise _invalid(
                "Unsupported reasoning_effort for Gemini.", "reasoning_effort"
            )
        generation_config["thinking_level"] = level
    request: dict[str, Any] = {
        "model": model,
        "system_instruction": "\n\n".join(part for part in system_parts if part),
        "input": steps,
        "tools": [
            {
                "type": "function",
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool["parameters"],
            }
            for tool in tools
        ],
        "stream": True,
        "store": False,
        "response_format": {"type": "text"},
        "generation_config": generation_config,
    }
    return request


def chat_request_for(
    wire: Wire,
    payload: dict[str, Any],
    *,
    owner: str,
    default_max_tokens: int,
    prompt_cache_key: str | None = None,
) -> dict[str, Any]:
    if wire == "messages":
        return chat_to_messages(payload, default_max_tokens=default_max_tokens)
    if wire == "interactions":
        return chat_to_interactions(payload, default_max_tokens=default_max_tokens)
    return chat_to_responses(
        payload,
        owner=owner,
        default_max_tokens=default_max_tokens,
        prompt_cache_key=prompt_cache_key,
    )


def prepare_native_responses(
    payload: dict[str, Any],
    *,
    owner: str,
    prompt_cache_key: str | None = None,
) -> dict[str, Any]:
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise _invalid("model is required.", "model")
    request = dict(payload)
    request["stream"] = True
    request["store"] = False
    if prompt_cache_key and not request.get("prompt_cache_key"):
        request["prompt_cache_key"] = prompt_cache_key
    include = request.get("include")
    if include is None:
        request["include"] = ["reasoning.encrypted_content"]
    elif isinstance(include, list):
        if "reasoning.encrypted_content" not in include:
            request["include"] = [*include, "reasoning.encrypted_content"]
    else:
        raise _invalid("include must be an array.", "include")
    if owner == "river" and isinstance(request.get("input"), list):
        request["input"] = [
            {**item, "role": "user"}
            if isinstance(item, dict)
            and item.get("type", "message") == "message"
            and item.get("role") in {"developer", "system"}
            else item
            for item in request["input"]
        ]
    if isinstance(request.get("reasoning"), dict):
        request["reasoning"] = {
            **request["reasoning"],
            "summary": request["reasoning"].get("summary", "auto"),
        }
    elif isinstance(request.get("reasoning_effort"), str):
        request["reasoning"] = {
            "effort": request.pop("reasoning_effort"),
            "summary": "auto",
        }
    return request


def _usage_from_responses(value: Any) -> Usage:
    if not isinstance(value, dict):
        return Usage()
    input_details = value.get("input_tokens_details")
    output_details = value.get("output_tokens_details")
    return Usage(
        input_tokens=int(value.get("input_tokens") or 0),
        output_tokens=int(value.get("output_tokens") or 0),
        total_tokens=int(value.get("total_tokens") or 0),
        cached_input_tokens=int(
            input_details.get("cached_tokens") or 0
            if isinstance(input_details, dict)
            else 0
        ),
        reasoning_tokens=int(
            output_details.get("reasoning_tokens") or 0
            if isinstance(output_details, dict)
            else 0
        ),
    )


def _decode_frame(frame_data: str) -> dict[str, Any] | None:
    try:
        value = json.loads(frame_data)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


async def decode_responses(response: httpx.Response) -> AsyncIterable[CanonicalEvent]:
    saw_tool = False
    tool_initial: dict[str, str] = {}
    tools_with_delta: set[str] = set()
    async for frame in iter_sse(response):
        if frame.comment is not None:
            yield KeepaliveEvent(frame.comment)
            continue
        event = _decode_frame(frame.data)
        if event is None:
            yield ErrorEvent("River sent an invalid Responses event.")
            return
        kind = event.get("type") or frame.event or ""
        if kind == "response.created":
            item = event.get("response")
            if isinstance(item, dict):
                yield StartEvent(
                    response_id=item.get("id")
                    if isinstance(item.get("id"), str)
                    else None,
                    model=item.get("model")
                    if isinstance(item.get("model"), str)
                    else None,
                    created=item.get("created_at")
                    if isinstance(item.get("created_at"), int)
                    else None,
                )
        elif kind == "response.output_text.delta":
            delta = event.get("delta")
            if isinstance(delta, str):
                yield TextDelta(delta)
        elif kind in {
            "response.reasoning_text.delta",
            "response.reasoning_summary_text.delta",
        }:
            delta = event.get("delta")
            if isinstance(delta, str):
                yield ReasoningDelta(delta)
        elif kind == "response.output_item.added":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                saw_tool = True
                key = event.get("item_id") or item.get("id") or item.get("call_id")
                call_id = item.get("call_id") or item.get("id") or key
                name = item.get("name")
                if (
                    isinstance(key, str)
                    and isinstance(call_id, str)
                    and isinstance(name, str)
                ):
                    arguments = item.get("arguments")
                    if isinstance(arguments, str) and arguments:
                        tool_initial[key] = arguments
                    yield ToolStart(key=key, call_id=call_id, name=name)
        elif kind == "response.function_call_arguments.delta":
            key = event.get("item_id") or event.get("call_id")
            delta = event.get("delta")
            if isinstance(key, str) and isinstance(delta, str):
                tools_with_delta.add(key)
                yield ToolArgumentsDelta(key, delta)
        elif kind in {"response.completed", "response.incomplete"}:
            body = event.get("response")
            if isinstance(body, dict):
                output = body.get("output")
                if isinstance(output, list):
                    for item in output:
                        if (
                            not isinstance(item, dict)
                            or item.get("type") != "function_call"
                        ):
                            continue
                        key = item.get("id") or item.get("call_id")
                        arguments = item.get("arguments")
                        if (
                            isinstance(key, str)
                            and key not in tools_with_delta
                            and isinstance(arguments, str)
                            and arguments
                        ):
                            tool_initial[key] = arguments
                for key, arguments in tool_initial.items():
                    if key not in tools_with_delta and arguments:
                        yield ToolArgumentsDelta(key, arguments)
                yield UsageEvent(_usage_from_responses(body.get("usage")))
                if kind == "response.incomplete":
                    details = body.get("incomplete_details")
                    reason = (
                        details.get("reason") if isinstance(details, dict) else None
                    )
                    finish = "length" if reason == "max_output_tokens" else "stop"
                else:
                    finish = "tool_calls" if saw_tool else "stop"
                yield FinishEvent(finish)
                return
        elif kind in {"response.failed", "error"}:
            body = event.get("response") or event
            error = body.get("error") if isinstance(body, dict) else None
            message = "River response failed."
            code = "response_failed"
            if isinstance(error, dict):
                message = str(error.get("message") or message)
                code = str(error.get("code") or code)
            elif isinstance(event.get("message"), str):
                message = event["message"]
            yield ErrorEvent(message, code)
            return
    yield ErrorEvent(
        "River stream ended before response.completed.", "incomplete_upstream_stream"
    )


async def decode_messages(response: httpx.Response) -> AsyncIterable[CanonicalEvent]:
    usage = Usage()
    stop_reason: str | None = None
    tool_initial: dict[str, str] = {}
    tools_with_delta: set[str] = set()
    async for frame in iter_sse(response):
        if frame.comment is not None:
            yield KeepaliveEvent(frame.comment)
            continue
        event = _decode_frame(frame.data)
        if event is None:
            yield ErrorEvent("River sent an invalid Messages event.")
            return
        kind = event.get("type") or frame.event or ""
        if kind == "message_start":
            message = event.get("message")
            if isinstance(message, dict):
                yield StartEvent(
                    response_id=message.get("id")
                    if isinstance(message.get("id"), str)
                    else None,
                    model=message.get("model")
                    if isinstance(message.get("model"), str)
                    else None,
                )
                value = message.get("usage")
                if isinstance(value, dict):
                    usage = Usage(
                        input_tokens=int(value.get("input_tokens") or 0),
                        output_tokens=int(value.get("output_tokens") or 0),
                        cached_input_tokens=int(
                            value.get("cache_read_input_tokens") or 0
                        ),
                    )
                    yield UsageEvent(usage)
        elif kind == "content_block_start":
            block = event.get("content_block")
            index = event.get("index")
            if not isinstance(block, dict) or not isinstance(index, int):
                continue
            block_type = block.get("type")
            if block_type == "tool_use":
                call_id = block.get("id")
                name = block.get("name")
                if isinstance(call_id, str) and isinstance(name, str):
                    initial = block.get("input")
                    arguments = (
                        json.dumps(initial, ensure_ascii=False, separators=(",", ":"))
                        if isinstance(initial, dict) and initial
                        else ""
                    )
                    if arguments:
                        tool_initial[str(index)] = arguments
                    yield ToolStart(str(index), call_id, name)
            elif block_type == "thinking" and isinstance(block.get("thinking"), str):
                yield ReasoningDelta(block["thinking"])
            elif block_type == "text" and isinstance(block.get("text"), str):
                yield TextDelta(block["text"])
        elif kind == "content_block_delta":
            index = event.get("index")
            delta = event.get("delta")
            if not isinstance(index, int) or not isinstance(delta, dict):
                continue
            delta_type = delta.get("type")
            if delta_type == "text_delta" and isinstance(delta.get("text"), str):
                yield TextDelta(delta["text"])
            elif delta_type == "thinking_delta" and isinstance(
                delta.get("thinking"), str
            ):
                yield ReasoningDelta(delta["thinking"])
            elif delta_type == "input_json_delta" and isinstance(
                delta.get("partial_json"), str
            ):
                tools_with_delta.add(str(index))
                yield ToolArgumentsDelta(str(index), delta["partial_json"])
        elif kind == "content_block_stop":
            index = event.get("index")
            if isinstance(index, int):
                key = str(index)
                if key not in tools_with_delta and tool_initial.get(key):
                    yield ToolArgumentsDelta(key, tool_initial[key])
        elif kind == "message_delta":
            delta = event.get("delta")
            if isinstance(delta, dict) and isinstance(delta.get("stop_reason"), str):
                stop_reason = delta["stop_reason"]
            value = event.get("usage")
            if isinstance(value, dict):
                usage.output_tokens = max(
                    usage.output_tokens, int(value.get("output_tokens") or 0)
                )
                usage.input_tokens = max(
                    usage.input_tokens, int(value.get("input_tokens") or 0)
                )
                yield UsageEvent(usage)
        elif kind == "message_stop":
            finish = {
                "tool_use": "tool_calls",
                "max_tokens": "length",
                "refusal": "content_filter",
            }.get(stop_reason or "", "stop")
            yield FinishEvent(finish)
            return
        elif kind == "error":
            error = event.get("error")
            message = "River Messages request failed."
            code = "messages_error"
            if isinstance(error, dict):
                message = str(error.get("message") or message)
                code = str(error.get("type") or code)
            yield ErrorEvent(message, code)
            return
    yield ErrorEvent(
        "River stream ended before message_stop.", "incomplete_upstream_stream"
    )


async def decode_interactions(
    response: httpx.Response,
) -> AsyncIterable[CanonicalEvent]:
    saw_tool = False
    tool_initial: dict[str, str] = {}
    tools_with_arguments: set[str] = set()
    async for frame in iter_sse(response):
        if frame.comment is not None:
            yield KeepaliveEvent(frame.comment)
            continue
        event = _decode_frame(frame.data)
        if event is None:
            yield ErrorEvent("River sent an invalid Interactions event.")
            return
        kind = event.get("event_type") or frame.event or ""
        if kind == "interaction.created":
            interaction = event.get("interaction")
            if isinstance(interaction, dict):
                yield StartEvent(
                    response_id=interaction.get("id")
                    if isinstance(interaction.get("id"), str)
                    else None,
                )
        elif kind == "step.start":
            step = event.get("step")
            index = event.get("index")
            if not isinstance(step, dict) or not isinstance(index, int):
                continue
            step_type = step.get("type")
            if step_type == "function_call":
                saw_tool = True
                call_id = step.get("id")
                name = step.get("name")
                if isinstance(call_id, str) and isinstance(name, str):
                    initial = step.get("arguments")
                    arguments = (
                        json.dumps(initial, ensure_ascii=False, separators=(",", ":"))
                        if isinstance(initial, dict) and initial
                        else ""
                    )
                    if arguments:
                        tool_initial[str(index)] = arguments
                    yield ToolStart(str(index), call_id, name)
            elif step_type == "thought":
                summary = step.get("summary")
                if isinstance(summary, list):
                    for part in summary:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            yield ReasoningDelta(part["text"])
            elif step_type == "model_output":
                content = step.get("content")
                if isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            yield TextDelta(part["text"])
        elif kind == "step.delta":
            index = event.get("index")
            delta = event.get("delta")
            if not isinstance(index, int) or not isinstance(delta, dict):
                continue
            delta_type = delta.get("type")
            if delta_type == "text" and isinstance(delta.get("text"), str):
                yield TextDelta(delta["text"])
            elif delta_type == "thought_summary":
                content = delta.get("content")
                if isinstance(content, dict) and isinstance(content.get("text"), str):
                    yield ReasoningDelta(content["text"])
            elif delta_type == "arguments_delta" and isinstance(
                delta.get("arguments"), str
            ):
                tools_with_arguments.add(str(index))
                yield ToolArgumentsDelta(str(index), delta["arguments"])
        elif kind == "step.stop":
            index = event.get("index")
            if isinstance(index, int):
                key = str(index)
                if key not in tools_with_arguments and tool_initial.get(key):
                    tools_with_arguments.add(key)
                    yield ToolArgumentsDelta(key, tool_initial[key])
        elif kind == "interaction.completed":
            interaction = event.get("interaction")
            if not isinstance(interaction, dict):
                continue
            for key, arguments in tool_initial.items():
                if key not in tools_with_arguments:
                    tools_with_arguments.add(key)
                    yield ToolArgumentsDelta(key, arguments)
            value = interaction.get("usage")
            if isinstance(value, dict):
                reasoning = int(value.get("total_thought_tokens") or 0)
                usage = Usage(
                    input_tokens=int(value.get("total_input_tokens") or 0)
                    + int(value.get("total_tool_use_tokens") or 0),
                    output_tokens=int(value.get("total_output_tokens") or 0)
                    + reasoning,
                    total_tokens=int(value.get("total_tokens") or 0),
                    cached_input_tokens=int(value.get("total_cached_tokens") or 0),
                    reasoning_tokens=reasoning,
                )
                yield UsageEvent(usage)
            status = interaction.get("status")
            if status == "failed":
                yield ErrorEvent("River interaction failed.", "interaction_failed")
                return
            if status == "incomplete":
                finish = "length"
            elif status == "requires_action" or saw_tool:
                finish = "tool_calls"
            else:
                finish = "stop"
            yield FinishEvent(finish)
            return
        elif kind == "error":
            error = event.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or error)
                code = str(
                    error.get("code") or error.get("status") or "interaction_error"
                )
            else:
                message = str(error or "River interaction failed.")
                code = "interaction_error"
            yield ErrorEvent(message, code)
            return
    yield ErrorEvent(
        "River stream ended before interaction.completed.",
        "incomplete_upstream_stream",
    )


def decode_stream(
    wire: Wire, response: httpx.Response
) -> AsyncIterable[CanonicalEvent]:
    if wire == "messages":
        return decode_messages(response)
    if wire == "interactions":
        return decode_interactions(response)
    return decode_responses(response)


async def accumulate(events: AsyncIterable[CanonicalEvent]) -> StreamAccumulator:
    result = StreamAccumulator()
    async for event in events:
        result.add(event)
    return result


async def collect_native_response(response: httpx.Response) -> dict[str, Any]:
    final_response: dict[str, Any] | None = None
    output_items: list[dict[str, Any]] = []
    async for frame in iter_sse(response):
        if frame.comment is not None:
            continue
        event = _decode_frame(frame.data)
        if event is None:
            raise UpstreamError(
                "River sent an invalid Responses event.",
                status_code=502,
                code="invalid_upstream_response",
            )
        kind = event.get("type") or frame.event or ""
        if kind == "response.output_item.done" and isinstance(event.get("item"), dict):
            output_items.append(event["item"])
        elif kind in {"response.completed", "response.incomplete"}:
            body = event.get("response")
            if isinstance(body, dict):
                final_response = dict(body)
        elif kind in {"response.failed", "error"}:
            body = event.get("response") or event
            error = body.get("error") if isinstance(body, dict) else None
            message = (
                error.get("message")
                if isinstance(error, dict)
                else event.get("message")
            ) or "River response failed."
            code = (
                str(error.get("code"))
                if isinstance(error, dict) and error.get("code")
                else "response_failed"
            )
            raise UpstreamError(
                str(message), status_code=502, code=code, error_type="upstream_error"
            )
        if final_response is not None:
            break
    if final_response is None:
        raise UpstreamError(
            "River stream ended before response.completed.",
            status_code=502,
            code="incomplete_upstream_stream",
        )
    if not final_response.get("output") and output_items:
        final_response["output"] = output_items
    if not isinstance(final_response.get("output"), list):
        final_response["output"] = output_items
    final_response.setdefault("object", "response")
    final_response.setdefault("status", "completed")
    return final_response
