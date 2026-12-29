"""Read an MCP request under a finite byte and time budget, before dispatch."""

import asyncio

from fastapi import Request, Response


async def read_body(request: Request, *, limit: int) -> bytearray | Response:
    raw = bytearray()
    try:
        async with asyncio.timeout(10):
            async for chunk in request.stream():
                if len(raw) + len(chunk) > limit:
                    return Response(status_code=413)
                raw.extend(chunk)
    except TimeoutError:
        return Response(status_code=408)
    return raw
