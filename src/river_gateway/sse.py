from __future__ import annotations

from collections.abc import AsyncIterable
from dataclasses import dataclass

import httpx


@dataclass(frozen=True, slots=True)
class SSEFrame:
    event: str | None
    data: str
    comment: str | None = None


async def iter_sse(response: httpx.Response) -> AsyncIterable[SSEFrame]:
    event_name: str | None = None
    data_lines: list[str] = []
    async for line in response.aiter_lines():
        if line == "":
            if data_lines:
                yield SSEFrame(event_name, "\n".join(data_lines))
            event_name = None
            data_lines = []
            continue
        if line.startswith(":"):
            yield SSEFrame(None, "", line[1:])
            continue
        field, separator, value = line.partition(":")
        if not separator:
            value = ""
        elif value.startswith(" "):
            value = value[1:]
        if field == "event":
            event_name = value
        elif field == "data":
            data_lines.append(value)
    if data_lines:
        yield SSEFrame(event_name, "\n".join(data_lines))
