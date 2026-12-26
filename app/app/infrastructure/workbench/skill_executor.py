"""Short requests to the isolated executor. Never launch scripts in this process."""

from __future__ import annotations

from uuid import UUID

import httpx
from pydantic import TypeAdapter, ValidationError

from app.domain.workbench.capabilities import (
    CapabilityError,
    ScriptInputNotSent,
    ScriptNotProvisioned,
)
from app.domain.workbench.script_contract_generated import (
    ScriptContainerMeter,
    ScriptExecution,
    ScriptNotStarted,
    ScriptStatus,
    ScriptStopped,
    execution_frame,
)


def configured_executor(settings):
    if (
        settings.workbench_skill_scripts_enabled
        and settings.workbench_provisioner_url
        and settings.workbench_provisioner_token
    ):
        return SkillExecutor(
            settings.workbench_provisioner_url, settings.workbench_provisioner_token
        )
    return None


class SkillExecutor:
    def __init__(self, url: str, token: str, *, transport=None):
        self.url, self.token, self.transport = url, token, transport

    def client(self, timeout):
        return httpx.AsyncClient(
            base_url=self.url,
            headers={"Authorization": "Bearer " + self.token},
            timeout=httpx.Timeout(timeout, connect=3),
            transport=self.transport,
            trust_env=False,
            follow_redirects=False,
        )

    async def offers(self, image):
        fingerprint = image.fingerprint()
        try:
            async with self.client(4) as client:
                reply = await client.get("/v1/program-environments/" + fingerprint)
                return reply.status_code == 200 and reply.json() == {
                    "fingerprint": fingerprint
                }
        except (httpx.HTTPError, ValueError):
            return False

    async def request(self, method: str, owner: str, run: str, body=None, *, suffix=""):
        path = f"/v1/script-executions/{UUID(owner)}/{UUID(run)}{suffix}"
        async with self.client(60 if suffix == "/prepare" else 20) as client:
            response = await client.request(method, path, json=body)
            if suffix == "/prepare" and response.status_code == 409:
                detail = response.json().get("detail")
                messages = {
                    "environment_unavailable_before_creation": "The requested script environment is unavailable",
                    "slot_occupied_before_creation": "Another script occupies the execution slot",
                    "isolation_unavailable_before_creation": "The required script isolation policy is unavailable",
                }
                if (
                    isinstance(detail, dict)
                    and detail.get("run_id") == str(run)
                    and detail.get("code") in messages
                ):
                    raise ScriptNotProvisioned(detail["code"], messages[detail["code"]])
            if method in ("PUT", "POST") and response.status_code in (
                401,
                403,
                409,
                422,
            ):
                raise CapabilityError(
                    "Script was not started: execution slot is busy or its configuration is unavailable"
                )
            response.raise_for_status()
            if suffix == "/stop-metered":
                return response.json()
            if suffix == "/container-meter":
                meter = TypeAdapter(
                    ScriptContainerMeter | ScriptNotStarted
                ).validate_json(response.content)
                if meter.run_id != UUID(run):
                    raise CapabilityError(
                        "Container meter belongs to a different execution"
                    )
                return meter
            if method == "DELETE":
                return ScriptStopped.model_validate_json(response.content).model_dump()
            return ScriptStatus.model_validate_json(response.content).model_dump()

    async def prepare(self, owner: str, run: str, body: dict):
        try:
            frame, _ = execution_frame(ScriptExecution.model_validate(body))
        except ValidationError as exc:
            raise ScriptNotProvisioned(
                "invalid_execution_before_creation",
                "Script inputs failed validation before reserving a container",
            ) from exc
        try:
            return await self.request(
                "POST", owner, run, frame.model_dump(), suffix="/prepare"
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ScriptNotProvisioned(
                "prepare_connection_not_established",
                "Could not connect to reserve the script container",
            ) from exc
        except httpx.HTTPError as exc:
            # A lost prepare reply does not establish that the worker was never created.
            raise ConnectionError("Script reservation outcome unavailable") from exc

    async def start(self, owner: str, run: str, body: dict):
        payload = ScriptExecution.model_validate(body).model_dump()
        try:
            return await self.request("PUT", owner, run, payload, suffix="/input")
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ScriptInputNotSent(
                "Could not connect to deliver the approved script input"
            ) from exc
        except (httpx.HTTPError, ValueError):
            # The durable call remains dispatching while the runner queries this exact Job.
            return {"state": "running"}

    async def _read(self, owner: str, run: str, suffix: str):
        try:
            return await self.request("GET", owner, run, suffix=suffix)
        except httpx.HTTPError as exc:
            raise ConnectionError("Script observation unavailable") from exc

    async def status(self, owner: str, run: str):
        return await self._read(owner, run, "")

    async def container_meter(
        self, owner: str, run: str
    ) -> ScriptContainerMeter | ScriptNotStarted:
        meter = await self._read(owner, run, "/container-meter")
        if not isinstance(meter, (ScriptContainerMeter, ScriptNotStarted)):
            raise CapabilityError("Container receipt unavailable")
        return meter

    async def stop_metered(self, owner: str, run: str):
        try:
            return await self.request("POST", owner, run, suffix="/stop-metered")
        except httpx.HTTPError as exc:
            raise ConnectionError("Script stop acknowledgement unavailable") from exc

    async def cancel(self, owner: str, run: str):
        try:
            await self.request("DELETE", owner, run)
        except (httpx.HTTPError, ValueError) as exc:
            raise CapabilityError(
                "Execution termination is not confirmed; retry or check its status. The execution deadline remains in force."
            ) from exc
