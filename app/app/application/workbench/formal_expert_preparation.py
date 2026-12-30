"""Editable bindings on a selected ordinary expert match. No grants or calls are issued."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from app.application.ports.expert_materials import ExpertMaterials, MaterialToken
from app.application.workbench.formal_expert_intake import (
    ENDED,
    REVISION,
    SELECTION,
    read_verified,
    selected_definition,
)
from app.application.workbench.preparation_accounts import account_choices
from app.application.workbench.turn_models import ChangedChoice, Selection
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.match_requirements import digest
from app.domain.workbench.ordinary_expert import CONFIRMED, ExecutionScope, MaterialPin

if TYPE_CHECKING:
    from app.application.workbench.find_expert import FindExpertService


PREPARATION = "task/formal_expert_preparation"
Digest = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExecutionConfirmation(Strict):
    revision: int = Field(strict=True, gt=0)
    preview_digest: Digest
    approved_increase: Digest | None = None
    resources: tuple[ExecutionScope, ...] = Field(min_length=1, max_length=1000)
    approved_actions: tuple[Digest, ...] = Field(default=(), max_length=1000)

    @field_validator("resources")
    @classmethod
    def unique_scopes(cls, items):
        if len(items) != len({item.scope_id for item in items}):
            raise ValueError("Duplicate resource selection")
        return tuple(sorted(items, key=lambda item: item.scope_id))

    @field_validator("approved_actions")
    @classmethod
    def unique_ids(cls, items):
        if len(items) != len(set(items)):
            raise ValueError("Duplicate action selection")
        return tuple(sorted(items))


class AccountPin(Strict):
    asset_id: UUID
    revision: int = Field(strict=True, gt=0)
    policies_digest: Digest


class AccountProbe(Strict):
    review_digest: Digest
    expected_revision: int = Field(strict=True, ge=0)
    values: dict[str, JsonValue] = Field(default_factory=dict, max_length=100)

    @field_validator("values")
    @classmethod
    def bounded_values(cls, values):
        from app.domain.workbench.formal_method_execution_generated import bounded_json

        bounded_json(values)
        pending = [values]
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                pending.extend(item.keys())
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
            elif isinstance(item, str) and chr(0) in item:
                raise ValueError("Method inputs cannot contain NUL")
        return values


class Preparation(AccountProbe):
    model_choices: dict[Literal["executor", "reviewer"], Selection]
    materials: dict[str, MaterialPin] = Field(max_length=64)
    accounts: dict[Digest, AccountPin] = Field(max_length=1000)
    # Explicit null carries the user's existing uncapped-budget choice.
    budget_limit: Annotated[Decimal, Field(gt=0, le=100000, decimal_places=2)] | None

    def bindings(self) -> dict[str, Any]:
        return {
            "values": self.values,
            "model_choices": {
                k: v.model_dump(mode="json") for k, v in self.model_choices.items()
            },
            "materials": {
                k: v.model_dump(mode="json") for k, v in self.materials.items()
            },
            "accounts": {
                k: v.model_dump(mode="json") for k, v in self.accounts.items()
            },
            "budget": {
                "currency": "CNY",
                "limit": format(self.budget_limit, ".2f")
                if self.budget_limit is not None
                else None,
            },
        }


async def check_materials(library, token, materials):
    requested = {}
    for pin in materials.values():
        requested.setdefault(pin["material_id"], set()).add(pin["version_no"])
    versions = {}
    names = {}
    for mid, numbers in requested.items():
        name, versions[mid] = await library.preparation_material(token, mid, numbers)
        if name is not None:
            names[mid] = name
    unavailable = [
        slot
        for slot, pin in materials.items()
        if (pin["version_no"], pin["sha256"]) not in versions[pin["material_id"]]
    ]
    return names, unavailable


async def prepare(
    service: FindExpertService,
    owner: str,
    task_id: str,
    library: ExpertMaterials,
    token: MaterialToken,
    *,
    browse: bool = False,
    probe: AccountProbe | None = None,
    body: Preparation | None = None,
    preview_revision: int | None = None,
    submission: ExecutionConfirmation | None = None,
) -> dict[str, Any]:
    from app.application.workbench.ordinary_expert_execution import (
        confirm_execution,
        execution_sources,
        replay,
    )
    from app.application.workbench.temporary_planning import PLAN
    from app.domain.workbench.formal_method_generated import FormalMethodDefinition

    repo = service.repo
    if submission:
        preview_revision = submission.revision
    async with repo.transaction():
        task = await repo.get_task(task_id, owner_actor_id=owner)
        if task["profile_id"] != "FIND_EXPERT" or str(task["profile_version"]) != "5":
            raise NotFound("No such formal match")
        receipt = await repo.latest_task_payload(task_id, CONFIRMED)
        if receipt and submission:
            return replay(receipt, submission)
        if receipt and body:
            raise StaleStateVersion(
                "This preparation already has a confirmed execution"
            )
        selection = await repo.list_task_events(task_id, types=(SELECTION,))
        temporary = await repo.latest_task_payload(task_id, PLAN)
        if (
            task["state"] != "SUCCEEDED"
            or not (selection or temporary)
            or await repo.latest_task_payload(task_id, ENDED)
            or await repo.list_task_events(task_id, types=(REVISION,))
        ):
            raise StaleStateVersion("Select an expert in the current question first")
        artifact = await repo.get_artifact(task_id=task_id, name="find_expert")
        review = await read_verified(repo, task, artifact)
        saved = await repo.latest_task_payload(task_id, PREPARATION)
    registry = service.formal_registry
    if registry is None:
        raise StaleStateVersion("The expert directory is unavailable")
    if temporary:
        from app.domain.workbench.planning_capabilities import (
            capabilities,
            same_runtime,
        )

        if not same_runtime(temporary["runtime"], capabilities(service)):
            raise StaleStateVersion(
                "Runner capabilities changed; rebuild this temporary sketch"
            )
        selected = temporary["reference"]
        definition = FormalMethodDefinition.model_validate(temporary["definition"])
        if (
            definition.digest() != selected["digest"]
            or temporary["approval"]["review_digest"] != review["review_digest"]
        ):
            raise StaleStateVersion("Temporary root differs from its reviewed problem")
    else:
        selected, definition, _ = await selected_definition(
            registry, owner, review, selection
        )
    inputs = definition.interfaces()["inputs"]
    from app.domain.workbench.formal_method_generated import MethodRef, ValueSlot

    slots = {
        name: ValueSlot.model_validate(item["slot"]) for name, item in inputs.items()
    }
    draft = body or probe
    if draft and (
        draft.review_digest != review["review_digest"]
        or any(
            name not in slots or not slots[name].accepts(value)
            for name, value in draft.values.items()
        )
    ):
        raise StaleStateVersion(
            "Inputs differ from the reviewed question or slot contract"
        )
    if body and not body.materials.keys() <= inputs.keys():
        raise StaleStateVersion("Unknown material input")
    bindings = (
        body.bindings()
        if body
        else saved["bindings"]
        if saved
        else {
            "values": {},
            "materials": {},
            "accounts": {},
            "model_choices": {},
            "budget": None,
        }
    )
    followup = task["original_input"]["input"].get("followup") or {}
    released_input = None
    prior = followup.get("released") if followup.get("kind") == "duty" else None
    from app.application.workbench.expert_duties import released_value

    if prior and "material" not in prior:
        async with repo.transaction():
            value = await released_value(
                repo, owner, followup["previous"], followup["period"], prior
            )
        if name := prior.get("value_slot"):
            if (
                name not in slots
                or not slots[name].accepts(value)
                or name in bindings["materials"]
            ):
                raise StaleStateVersion("Released value differs from selected input")
            if (body or saved) and digest(bindings["values"].get(name)) != digest(
                value
            ):
                raise StaleStateVersion("Review the released input")
            bindings["values"][name] = value
            released_input = name
    is_temp = bool(temporary and temporary["local_root"])
    if preview_revision is not None and (
        not saved or saved["revision"] != preview_revision
    ):
        raise StaleStateVersion("Save and review the current preparation first")
    from app.application.workbench.formal_expert_preview import fixed_graph

    graph, graph_issue = await fixed_graph(
        registry,
        owner,
        selected,
        definition,
        probe.values if probe else bindings["values"],
        temporary=is_temp,
    )
    if probe:
        async with repo.transaction():
            await repo.get_task(task_id, owner_actor_id=owner)
            if (
                probe.expected_revision != (saved["revision"] if saved else 0)
                or saved != await repo.latest_task_payload(task_id, PREPARATION)
                or await repo.list_task_events(
                    task_id, types=(REVISION, ENDED, CONFIRMED)
                )
            ):
                raise StaleStateVersion("Review the current preparation first")
            rows, choices = account_choices(
                selected,
                definition,
                graph,
                await repo.capability_assets(owner),
                registry.methods.operations,
            )
        return {
            "account_rows": rows,
            "account_options": choices,
            "account_issue": graph_issue,
        }
    materials = bindings["materials"]
    user_token = await token() if materials or browse else None
    if (materials or browse) and not user_token:
        raise StaleStateVersion("Verify the account before selecting materials")
    shelf = await library.preparation_shelf(user_token) if browse and user_token else []
    if (
        followup.get("kind") == "duty"
        and (slot := followup.get("material_slot"))
        and (body or saved)
    ):
        # KnowBase output-zone objects become executable inputs only after the
        # owner converts one to data. Verify the immutable conversion provenance.
        from app.application.workbench.expert_duties import check_released_output

        async with repo.transaction():
            subject = await repo.subject_of_actor(owner)
        if not subject:
            raise NotFound("No such owner")
        await check_released_output(library, subject, followup["released"])
        selected_pin = materials.get(slot)
        if (
            not selected_pin
            or not user_token
            or not await library.is_converted_output(
                user_token, selected_pin, followup["released"]["material"]
            )
        ):
            raise StaleStateVersion(
                "Choose the first data version converted from the released output"
            )
    names, invalid_materials = await check_materials(library, user_token, materials)
    async with repo.transaction():
        await repo.get_task(task_id, owner_actor_id=owner, for_update=True)
        if await repo.list_task_events(task_id, types=(REVISION, ENDED)):
            raise StaleStateVersion("The question has been revised")
        receipt = await repo.latest_task_payload(task_id, CONFIRMED)
        if receipt and submission:
            return replay(receipt, submission)
        if receipt and body:
            raise StaleStateVersion(
                "This preparation already has a confirmed execution"
            )
        if (body or submission) and prior and "material" not in prior:
            # The same commission lock serializes withdrawal and final binding.
            await released_value(
                repo, owner, followup["previous"], followup["period"], prior
            )
        current = await repo.latest_task_payload(task_id, PREPARATION)
        revision = current["revision"] if current else 0
        # Lock only assets the user is saving. Other owners' installations never enter the choices.
        if body or submission:
            from app.application.workbench.instruction_models import uses_instructions

            if uses_instructions(graph):
                await repo.lock_preferences(owner)
            for asset_id in sorted(
                {p["asset_id"] for p in bindings["accounts"].values()}
            ):
                await repo.capability_asset(owner, asset_id, lock=True)
        assets = await repo.capability_assets(owner)
        rows, options = account_choices(
            selected, definition, graph, assets, registry.methods.operations
        )
        invalid_accounts = [
            k
            for k, p in bindings["accounts"].items()
            if not any(o["pin"] == p for o in options.get(k, ()))
        ]
        if body:
            if body.model_choices:
                from app.application.workbench.instruction_models import (
                    models_for_graph,
                )

                models = await models_for_graph(
                    service, owner, task, definition, graph, bindings["model_choices"]
                )
                if not body.model_choices.keys() <= models.pins.keys():
                    raise ChangedChoice(
                        "Check the current model, account and review requirements"
                    )
            if invalid_materials or invalid_accounts:
                raise StaleStateVersion(
                    "A material version or execution account is unavailable",
                    materials=invalid_materials,
                    accounts=invalid_accounts,
                )
            same = current is not None and digest(current["bindings"]) == digest(
                bindings
            )
            if body.expected_revision != revision and not (
                same and body.expected_revision == revision - 1
            ):
                raise StaleStateVersion("Preparation was edited in another window")
            if not same:
                revision += 1
                await repo.append_event(
                    session_id=str(task["session_id"]),
                    task_id=task_id,
                    kind="task",
                    event_type=PREPARATION,
                    payload={
                        "revision": revision,
                        "review_digest": review["review_digest"],
                        "reference": selected,
                        "bindings": bindings,
                    },
                )
        elif saved != current:
            raise StaleStateVersion(
                "Preparation changed while its bindings were being checked"
            )
        if preview_revision is not None:
            from app.application.workbench.formal_expert_preview import (
                execution_preview,
            )

            if "model_choices" not in bindings:
                raise ChangedChoice(
                    "Review and save model selections before requesting approval"
                )
            subject = await repo.subject_of_actor(owner)
            preview, local_sources, model_quotes = await execution_preview(
                task,
                revision,
                selected,
                review["review_digest"],
                definition,
                slots,
                bindings,
                graph,
                graph_issue,
                invalid_materials,
                invalid_accounts,
                assets,
                service,
                owner,
                subject,
                scope=await repo.commission_budget(task_id),
                temporary=is_temp,
            )
            sources, unavailable = execution_sources(
                graph, preview, subject, assets, registry.methods, local_sources
            )
            if (
                any(s.kind == "service_function" for s in local_sources.values())
                and not service.material_read_enabled
            ):
                unavailable = "driver_unavailable"
            from app.application.workbench.business_actions import offer_actions

            if not unavailable:
                from app.domain.workbench.projects import command_link_ready

                environment = await repo.get_environment(
                    str(task["environment_id"]), owner_actor_id=owner
                )
                if not command_link_ready(environment):
                    unavailable = "environment_offline"
            preview["dispatch_gap"] = unavailable
            from app.application.workbench.execution_permissions import offer_scopes

            offer_scopes(owner, preview, sources)
            offer_actions(owner, task, definition, graph, preview, sources)
            preview["preview_digest"] = digest(
                [preview, [s.fingerprint() for s in sources.values()]]
            )
            if submission:
                if (
                    graph is None
                    or unavailable
                    or submission.preview_digest != preview["preview_digest"]
                    or submission.approved_increase
                    != (
                        preview["preview_digest"]
                        if preview["work_budget"]["increase"]
                        else None
                    )
                ):
                    raise StaleStateVersion("Execution scope changed or is incomplete")
                from app.application.workbench.instruction_models import retain_rates

                await retain_rates(repo, owner, model_quotes.values())
                root_ref = MethodRef.model_validate(selected)
                expected = {node.reference: node.definition for node in graph.nodes}
                if not is_temp:
                    expected[root_ref] = definition
                live = await registry.closure_definitions(
                    owner,
                    root_ref,
                    set(expected),
                    temporary=is_temp,
                    local_only=True,
                    locked=True,
                )
                if live != expected:
                    raise StaleStateVersion("Method registration changed since preview")
                return await confirm_execution(
                    repo,
                    owner,
                    task,
                    selected,
                    definition,
                    graph,
                    preview,
                    sources,
                    temporary=is_temp,
                    resources=submission.resources,
                    approved_actions=submission.approved_actions,
                )
            return preview
    from app.application.workbench.ordinary_material import declared_material_slots
    from app.domain.workbench.formal_method_generated import Orchestration

    proc = definition.procedure
    dynamic = isinstance(proc, Orchestration) and bool(
        proc.has_candidate_choice or proc.has_step_batch or proc.object_batch
    )
    material_slots = declared_material_slots(definition)
    return {
        "execution": receipt,
        "input_types": {
            name: slot.schema_.get("type")
            if isinstance(slot.schema_.get("type"), str)
            else "json"
            for name, slot in slots.items()
        },
        "material_slots": material_slots,
        "released_input": released_input,
        "account_inputs": dynamic,
        "revision": revision,
        "bindings": bindings,
        "account_options": options,
        "account_rows": rows,
        "account_issue": graph_issue,
        "materials": shelf,
        "material_names": names,
        "invalid_materials": invalid_materials,
        "invalid_accounts": invalid_accounts,
    }
