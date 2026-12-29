"""Coordinate one pre-approved read. Driver messages are observations, never authority."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from pydantic import ValidationError

from app.application.ports.oauth import BeforeSend, PageRecorder
from app.application.workbench.browser_channel import BrowserChannel, BrowserStream
from app.domain.workbench.browser_operations import (
    Binding,
    BrowserBinding,
    Document,
    FileListing,
    Inspected,
    InventoryReport,
    Message,
    ReadForm,
    Step,
    Stopped,
    Verified,
    text_proof,
)
from app.domain.workbench.capabilities import CapabilityError, CapabilityOutcomeUnknown
from app.domain.workbench.tool_operations import McpOperation

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


class DocumentSource(Protocol):
    async def read(self, step: int, authorize: BeforeSend) -> str: ...
    async def original(self, listing: FileListing, authorize: BeforeSend) -> bytes: ...


class CloudBrowser(Protocol):
    def connect(
        self, owner: str, run: UUID
    ) -> AbstractAsyncContextManager[BrowserStream]: ...
    def documents(self, form: ReadForm, key: str) -> DocumentSource: ...


async def receive[T: Binding](channel: BrowserChannel, model: type[T]) -> T:
    raw = await channel.receive()
    try:
        return model.model_validate_json(raw)
    except ValidationError:
        try:
            Stopped.model_validate_json(raw)
        except ValidationError:
            raise OSError("Unverified browser message") from None
        raise CapabilityError("Browser stopped before verification") from None


async def run_lookup(
    binding: BrowserBinding,
    arguments: dict,
    *,
    action: UUID,
    generation: int,
    channel: BrowserStream,
    documents: DocumentSource,
    authorize: BeforeSend,
    observe: Callable[[str, int, str | None], Awaitable[None]],
    expected_entry: str | None = None,
) -> Verified:
    key = binding.key(arguments)
    sent = []

    async def read(number: int) -> tuple[str, str]:
        async def dispatch() -> None:
            await authorize()
            await observe("request", number, None)
            sent.append(number)

        page = await documents.read(number, dispatch)
        proof = text_proof(page)
        await observe("response", number, proof)
        if number == 1 and expected_entry is not None and proof != expected_entry:
            raise CapabilityError("The original page changed before input")
        return page, proof

    def identity(msg: Message, number: int) -> None:
        if msg.action != action or msg.generation != generation or msg.seq != number:
            raise CapabilityError("Wrong browser action, generation or sequence")

    try:
        async with asyncio.timeout(90):
            stream = BrowserChannel(channel)
            await stream.open()
            report = await receive(stream, InventoryReport)
            if report.inventory != binding.inventory:
                raise CapabilityError("The browser or its tool definitions changed")
            await authorize()
            await channel.send(
                dict(
                    challenge=str(report.challenge),
                    action=str(action),
                    generation=generation,
                    expires=int(time.time() * 1000) + 90000,
                    plan=dict(**binding.form.model_dump(), argument=key),
                )
            )
            last = text_proof(str(report.challenge))
            pages = {}
            for number, step in enumerate(("navigate", "type", "submit", "verify"), 1):
                msg = await receive(stream, Step)
                identity(msg, number)
                if msg.step != step or ((msg.proof == last) != (number == 1)):
                    raise CapabilityError("Unexpected browser step or unchanged target")
                last = msg.proof
                await authorize()
                await observe(step, number, last)
                await channel.send(
                    dict(**msg.model_dump(mode="json", exclude={"kind"}), permit=True)
                )
                if number in (1, 3):
                    request = await receive(stream, Document)
                    identity(request, number)
                    body, proof = await read(number)
                    pages[number] = proof
                    await channel.send(
                        dict(
                            **request.model_dump(mode="json", exclude={"kind"}),
                            body=body,
                            digest=proof,
                        )
                    )
            result = await receive(stream, Verified)
            identity(result, 4)
            if (
                result.proof != last
                or result.argument != key
                or result.entryDigest != pages[1]
                or result.resultDigest != pages[3]
            ):
                raise CapabilityError("Page or query differs from the approved lookup")
            binding.form.check_value(result.value)
            await authorize()
            await observe("verified", 4, last)
            return result
    except (TimeoutError, EOFError, OSError):
        if sent:
            raise CapabilityOutcomeUnknown(
                "The browser stream ended after dispatch"
            ) from None
        raise CapabilityError("Browser unavailable before dispatch") from None


async def discover(
    executor: CloudBrowser | None,
    operations: Sequence[McpOperation],
    owner: str,
    *,
    record_page: PageRecorder | None = None,
) -> list[dict[str, Any]]:
    """Require a matching fresh sandbox inventory before publishing any mapping."""
    from uuid import uuid4

    if not executor or not operations:
        raise CapabilityError("No verified cloud browser is available")
    try:
        async with executor.connect(owner, uuid4()) as channel:
            async with asyncio.timeout(15):
                stream = BrowserChannel(channel)
                await stream.open()
                report = await receive(stream, InventoryReport)
                await channel.send(dict(inspect=str(report.challenge)))
                done = await receive(stream, Inspected)
                if done.challenge != report.challenge:
                    raise CapabilityError("Inventory belongs to a different sandbox")
    except (TimeoutError, EOFError, OSError):
        raise CapabilityError("Browser inventory unavailable") from None
    tools = []
    for op in operations:
        if not op.browser or op.browser.inventory != report.inventory:
            raise CapabilityError("Browser definitions must be reviewed again")
        tools.append(op.browser.descriptor(op.tool_name))
    if record_page:
        await record_page(1, tools, None)
    return tools


async def dispatch(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    connection: dict[str, Any],
    intent: dict[str, Any],
    before_send: BeforeSend,
) -> dict[str, Any]:
    """Retain the one existing business approval and stop on every changed condition."""
    from app.domain.workbench.capabilities import digest

    policy = svc.operations.require_source(
        connection["detail"]["url"], intent["tool"]["name"], call["registration_digest"]
    )
    binding = policy.browser
    if (
        not binding
        or not svc.browser_executor
        or connection["detail"]["auth"] != "none"
        or policy.policy_digest != intent["operation"]["policy_digest"]
        or binding.preview() != intent["operation"]["browser"]
    ):
        raise CapabilityError("Browser binding changed")
    generation = 1
    action = UUID(str(call["id"]))

    async def authorize() -> None:
        await svc.delivery.check_before_send(owner, call, intent)

    async def observe(event: str, step: int, proof: str | None) -> None:
        async with svc.repo.transaction(independent=True):
            current = await svc.repo.capability_call(owner, str(action), lock=True)
            if current["digest"] != call[
                "digest"
            ] or not await svc.repo.record_browser_step(
                owner, action, generation, step, event, proof
            ):
                raise CapabilityOutcomeUnknown("Check the original browser action")

    await before_send()
    await observe("claimed", 0, digest(binding.inventory.model_dump()))
    async with svc.browser_executor.connect(owner, action) as channel:
        verified = await run_lookup(
            binding,
            intent["arguments"],
            action=action,
            generation=generation,
            channel=channel,
            documents=svc.browser_executor.documents(
                binding.form, binding.key(intent["arguments"])
            ),
            authorize=authorize,
            observe=observe,
            expected_entry=(intent.get("view_basis") or {}).get("entry_digest"),
        )
    return {
        "isError": False,
        "structuredContent": {
            binding.argument_field: verified.argument,
            binding.result_field: verified.model_dump(mode="json")["value"],
        },
    }
