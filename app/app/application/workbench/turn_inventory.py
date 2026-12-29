"""One wire projection for admission and MCP discovery."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.application.workbench import skill_use
from app.application.workbench.gateway_helpers import descriptor, registered_helpers
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.operation_needs import HELPER
from app.domain.workbench.resource_context import (
    PAGE_BYTES,
    SEARCH,
    Allowance,
    Prompt,
    wire_bytes,
)
from app.domain.workbench.service_functions import FunctionRevision

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities

type Record = dict[str, Any]
type Catalog = dict[str, Record]


def declarations(
    runtime: Record, tools: Catalog, helpers: dict[str, FunctionRevision]
) -> list[Record]:
    return [
        {
            "name": key,
            "description": "Request user approval for "
            + spec["tool"]["name"]
            + ". "
            + spec["tool"]["description"]
            + (
                " This call waits for user approval and returns the actual operation result. Never claim success before receiving it."
                if runtime.get("method")
                or spec.get("execution_kind")
                in {
                    "skill_script",
                    "formal_probe",
                    "formal_method_model",
                    "conversation_program",
                }
                else " This stages the operation only; use action_result after approval. Never claim success while awaiting approval."
            ),
            "inputSchema": skill_use.input_schema(spec, runtime.get("packages")),
            # This broker only stages a local approval record. It does not
            # run the remote operation or modify external resources.
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": bool(runtime.get("method")),
                "openWorldHint": bool(runtime.get("method")),
            },
        }
        for key, spec in tools.items()
    ] + [descriptor(revision) for revision in helpers.values()]


class InventoryWithheld(CapabilityError):
    """The intact declaration cannot be provided before dispatch."""


@dataclass(frozen=True)
class Inventory:
    tools: Catalog
    packages: Catalog
    programs: list[Record]
    helpers: dict[str, FunctionRevision]
    report: Record
    discovery: str | None = None


def revision(tools: Catalog, packages: Catalog) -> str:
    return digest([tools, packages])


def cost(
    tools: Catalog,
    packages: Catalog,
    helpers: dict[str, FunctionRevision],
    inputs: list[Record],
    method: Record | None,
) -> int:
    if not (tools or helpers or inputs):
        return 0
    return wire_bytes(
        {
            "tools": declarations(
                {"packages": packages, "method": method}, tools, helpers
            ),
            "input": inputs,
        }
    )


async def activate(
    svc: Capabilities,
    owner: str,
    session: Record,
    fresh: Record,
    assets: Sequence[Record],
    tools: Catalog,
    packages: Catalog,
    programs: list[Record],
    helpers: dict[str, FunctionRevision],
    inputs: list[Record],
    *,
    method: Record | None,
    binding: Record | None,
    prompt: Prompt | None,
) -> Inventory:
    from app.application.workbench.runtime_preparation import describe_skills

    last = None
    if prompt and session.get("thread_id"):
        last = await svc.repo.thread_context_report(
            owner, str(session["id"]), session["thread_id"]
        )
    allowance = Allowance.calculate(svc.resource_windows, prompt, last)
    count = len(tools) + len(packages)
    report: Record = {
        "candidates": count,
        "limit": allowance.declaration_bytes,
        "basis": allowance.basis,
        "entry_limit": allowance.entries,
    }
    # Never produce the full list of Skill summaries just to learn that the
    # count alone is over budget. No program is consumed on a search turn.
    if count <= allowance.entries:
        additions: list[Record] = []
        describe_skills(packages, fresh, assets, tools, additions)
        size = cost(tools, packages, helpers, inputs + additions, method)
        report["candidate_bytes"] = size
        if size <= allowance.declaration_bytes:
            inputs.extend(additions)
            return Inventory(
                tools,
                packages,
                programs,
                helpers,
                {**report, "bytes": size, "loaded": count},
            )
    if count < 2 or not binding or binding["mode"] != "session" or method:
        raise InventoryWithheld(
            "Reduce the selection. The complete declarations do not fit this turn"
        )
    lookup = await registered_helpers(svc.repo, [SEARCH])
    if SEARCH not in lookup:
        raise InventoryWithheld("Scoped search is not registered. Narrow this turn")
    # Even a previously valid tool name cannot be called on a search turn.
    # In particular skill_read, action_result and program execution are absent.
    if HELPER in helpers and any(spec.get("connection_id") for spec in tools.values()):
        lookup[HELPER] = helpers[HELPER]
    inputs.append(
        {
            "type": "text",
            "text": "The selection exceeds this turn's declaration budget. Search the selected summaries only if needed. "
            "No business operation can run this turn. For a relevant MCP operation request a separate owner decision if available. "
            "For a Skill, program or method explain which item the owner should choose for one message. Never claim execution.",
        }
    )
    required = cost({}, {}, lookup, inputs, None)
    if required + PAGE_BYTES > allowance.declaration_bytes:
        raise InventoryWithheld("Insufficient space for one search page")
    return Inventory(
        {},
        {},
        [],
        lookup,
        {
            **report,
            "bytes": required,
            "loaded": 0,
            "pages": (allowance.declaration_bytes - required) // PAGE_BYTES,
        },
        revision(tools, packages),
    )
