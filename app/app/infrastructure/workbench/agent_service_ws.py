"""会合点 `/service` 的 WebSocket 实现（0022）：工作台这头一问一答。规矩与错误映射在 application.workbench.agent_service。"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from contextlib import asynccontextmanager
from typing import Any

from app.application.workbench.agent_service import (
    CALL_TIMEOUT_SECONDS,
    MAX_FRAME_BYTES,
    REJECT_REASONS,
    SERVICE_PROTOCOL,
    SERVICE_SOFTWARE,
    AgentRefused,
    AgentServiceFailed,
)
from app.application.workbench.tokens import TokenIssuer
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.link_operations import (
    BEGIN,
    DECIDE,
    RELEASE,
    SELECT,
    Begin,
    Decision,
    LocalReceipt,
    OriginalBytes,
    PickOriginal,
    ReleaseOriginal,
)


class WsAgentService:
    """普通请求一问一答，本机查询在原服务流内逐步核权。"""

    def __init__(
        self,
        relay_url: str,
        issuer: TokenIssuer,
        *,
        timeout: float = CALL_TIMEOUT_SECONDS,
    ) -> None:
        self.url = relay_url.rstrip("/") + "/service"
        self.issuer = issuer
        self.timeout = timeout

    async def call(
        self,
        relay_user: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        wait_seconds: float | None = None,
    ) -> dict[str, Any]:
        async with self._stream(relay_user) as ws:
            timeout = self.timeout if wait_seconds is None else wait_seconds
            return await _exchange(ws, 1, method, params or {}, timeout)

    async def run_local(self, request: Begin, review) -> LocalReceipt:
        """One authenticated stream per task. Never reconnect to send an input."""
        Begin.model_validate(request)
        async with self._stream(request.task.relay_user) as ws:
            command: Begin | Decision = request
            for sequence in range(1, 2001):
                raw = await _exchange(
                    ws,
                    sequence,
                    BEGIN if sequence == 1 else DECIDE,
                    command.model_dump(),
                    5,
                )
                report = LocalReceipt.model_validate(raw)
                decision = await review(report)
                if decision is None:
                    return report
                command = decision
        raise AgentServiceFailed("Too many local status changes")

    async def collect_original(self, request: PickOriginal, authorize) -> bytes:
        """The picker and its one-time release must share the very same stream."""
        payload = request.model_dump()
        async with self._stream(request.request.task.relay_user) as ws:
            await authorize()
            remaining = request.expires - time.time()
            if remaining <= 0:
                raise CapabilityError("File request expired")
            raw = await _exchange(ws, 1, SELECT, payload, remaining)
            selected = ReleaseOriginal.model_validate(raw)
            if selected.transfer_digest != digest(payload):
                raise CapabilityError("Unrelated selection")
            await authorize()
            if time.time() >= request.expires:
                raise CapabilityError("File selection expired")
            raw = await _exchange(ws, 2, RELEASE, selected.model_dump(), 5)
            reply = OriginalBytes.model_validate(raw)
            if (
                reply.transfer_digest != selected.transfer_digest
                or reply.challenge != selected.challenge
                or time.time() >= request.expires
            ):
                raise CapabilityError("Mismatched release")
            content = base64.b64decode(reply.content, validate=True)
            if base64.b64encode(content).decode("ascii") != reply.content:
                raise CapabilityError("Non-canonical original")
            return content

    @asynccontextmanager
    async def _stream(self, relay_user: str):
        from websockets.asyncio.client import connect

        token = self.issuer.workbench_token(relay_user).token
        hello = {
            "type": "hello",
            "proto": SERVICE_PROTOCOL,
            "role": "workbench",
            "user": relay_user,
            "token": token,
            "software": SERVICE_SOFTWARE,
        }
        try:
            async with connect(
                self.url, open_timeout=10, max_size=MAX_FRAME_BYTES + 4096
            ) as ws:
                await ws.send(json.dumps(hello))
                first = _as_dict(await asyncio.wait_for(ws.recv(), 15))
                if first.get("type") == "reject":
                    reason = str(first.get("reason") or "")
                    exc_type = REJECT_REASONS.get(reason, AgentServiceFailed)
                    raise exc_type(f"relay refused: {reason or 'unknown'}")
                if first.get("type") != "welcome":
                    raise AgentServiceFailed("relay did not welcome the service stream")
                yield ws
        except WorkbenchError:
            raise
        except (OSError, ValueError, TimeoutError) as exc:
            raise AgentServiceFailed("agent service stream unreachable") from exc
        except Exception as exc:  # websockets 的异常族
            raise AgentServiceFailed("agent service stream failed") from exc


async def _exchange(
    ws, sequence: int, method: str, params: dict, wait_seconds: float
) -> dict[str, Any]:
    request = {"jsonrpc": "2.0", "id": sequence, "method": method, "params": params}
    async with asyncio.timeout(wait_seconds):
        await ws.send(json.dumps(request))
        while True:
            frame = _as_dict(await ws.recv())
            response_id = frame.get("id")
            if type(response_id) is int and response_id == request["id"]:
                if (
                    frame.get("jsonrpc") != "2.0"
                    or "method" in frame
                    or ("result" in frame) == ("error" in frame)
                ):
                    raise AgentServiceFailed("invalid agent response envelope")
                break
    error = frame.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        raise AgentRefused(
            code if isinstance(code, int) else -32000,
            str(error.get("message") or "agent refused"),
        )
    result = frame.get("result")
    if not isinstance(result, dict):
        raise AgentServiceFailed("agent answered without a result")
    return result


def _as_dict(raw: str | bytes) -> dict[str, Any]:
    if isinstance(raw, bytes):
        raise AgentServiceFailed("binary frame on the service stream")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise AgentServiceFailed("service frame is not an object")
    return value
