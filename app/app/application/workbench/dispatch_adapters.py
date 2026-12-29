"""Route an approved non-script call through exactly one checked adapter."""

from __future__ import annotations

import json
from collections.abc import (
    Awaitable,
    Callable,
)
from typing import TYPE_CHECKING, Any

from app.application.workbench.call_policy import (
    send_mcp,
)
from app.application.workbench.task_output_reader import TOOL as TASK_OUTPUT_TOOL
from app.application.workbench.upstream_dispatch import upstream_slot
from app.domain.workbench.call_approval import scoped_result
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityOutcomeUnknown,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def invoke(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    connection: dict[str, Any],
    intent: dict[str, Any],
    knowbase_read: dict[str, Any] | None,
    before_send: Callable[[], Awaitable[None]],
) -> dict[str, Any]:
    call_id = call["id"]
    if (intent.get("operation") or {}).get("local"):
        from app.application.workbench.link_dispatch import (
            dispatch as local_lookup,
        )

        result = await local_lookup(svc, owner, call, connection, intent, before_send)
    elif (intent.get("operation") or {}).get("browser"):
        from app.application.workbench.browser_lookup import (
            dispatch as browse,
        )

        result = await browse(svc, owner, call, connection, intent, before_send)
    elif connection["kind"] == "service_function":
        subject = await svc.repo.subject_of_actor(owner)
        if not subject or svc.data_function is None:
            raise CapabilityError("KnowBase function execution is unavailable")
        session = await svc.repo.get_session(call["session_id"], owner_actor_id=owner)
        await before_send()
        receipt = await svc.data_function.invoke(
            connection["function"],
            subject=subject,
            sandbox=str(session["sandbox_id"]),
            call_id=call_id,
            arguments=intent["function_arguments"],
            method_read=knowbase_read,
        )
        if (
            "material_sha256" in intent
            and receipt["output"]["source"]["sha256"] != intent["material_sha256"]
        ):
            raise CapabilityOutcomeUnknown(
                "KnowBase content differs from the confirmed material digest"
            )
        result = {
            "isError": False,
            "structuredContent": receipt["output"],
            **(
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(receipt["output"], ensure_ascii=False),
                        }
                    ]
                }
                if knowbase_read
                else {}
            ),
            "function_receipt": {
                "call_id": receipt["call_id"],
                "digest": receipt["digest"],
            },
        }
    elif (
        svc.task_outputs_url
        and connection["detail"]["url"] == svc.task_outputs_url
        and intent["tool"]["name"] == TASK_OUTPUT_TOOL
    ):
        from app.application.workbench.task_output_reader import (
            read_approved,
        )

        await before_send()
        result = await read_approved(svc.repo, owner, call, intent)
    else:
        async with upstream_slot(svc.repo, owner, call_id, connection):
            if connection["detail"].get("auth") == "oauth":
                result = await svc.oauth.call(
                    owner, connection, intent, before_send=before_send
                )
            else:
                if connection["detail"]["url"] in svc.oauth.urls:
                    raise CapabilityError(
                        "This service requires a verified OAuth connection"
                    )
                async with svc.repo.transaction(independent=True):
                    token = await svc.library.bearer(owner, connection)
                result = await send_mcp(
                    svc.remote,
                    connection["detail"]["url"],
                    token,
                    intent["tool"]["name"],
                    intent["arguments"],
                    before_send=before_send,
                )
    return scoped_result(intent.get("operation", {}), result)
