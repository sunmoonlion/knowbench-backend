"""Direct formal actions through the shared approval, call and adapter boundary.

Task/Attempt and the persisted test request establish host provenance. No model
turn, MCP observation or conversation capability token is manufactured here.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from app.application.workbench.call_policy import authorize_operation
from app.application.workbench.ledger import Ledger
from app.application.workbench.method_calls import root_call
from app.application.workbench.program_environment_requests import pinned_image
from app.application.workbench.task_output_reader import TOOL as TASK_OUTPUT_TOOL
from app.domain.workbench.capabilities import (
    ActionDecision,
    CapabilityError,
    digest,
    require_open_protocol,
)
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.formal_adapter import host_kind, live_registration
from app.domain.workbench.formal_execution import (
    FormalTaskSnapshot,
    case_key,
    direct_procedure,
    execution_slot,
    expanded_plan,
    host_snapshot,
    probe_procedure,
    recursive_plan,
    validate_values,
)
from app.domain.workbench.formal_host import (
    check_host_inputs,
    host_call_key,
    host_intent_digest,
)
from app.domain.workbench.formal_method_admission_generated import (
    FormalMethodValidationRequest,
)
from app.domain.workbench.formal_method_execution_generated import (
    FormalMethodExecutionRequest,
    bounded_json,
)
from app.domain.workbench.formal_model import (
    is_probe_call,
    model_call_key,
    model_intent_digest,
    probe_context,
)
from app.domain.workbench.incubation_tools import TaskGrants
from app.domain.workbench.method_authorization import (
    MethodAuthorization,
    PermissionGrant,
    delegate,
    grant_binding,
)
from app.domain.workbench.method_capabilities import AccessRequirement
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.ordinary_expert import ConsumerPlan
from app.domain.workbench.program_execution import admit_program_input
from app.domain.workbench.program_extraction import program_arguments
from app.domain.workbench.skill_execution import public_call
from app.domain.workbench.states import AttemptState, TaskState, WaitingReason


def _driver(snapshot: FormalTaskSnapshot | ConsumerPlan) -> Literal["host", "model"]:
    return (
        snapshot.driver if isinstance(snapshot, FormalTaskSnapshot) else snapshot.caller
    )


@dataclass(frozen=True)
class ProbeTarget:
    """Describes an eligible tool. It cannot be dispatched without approved inputs."""

    asset: dict
    registration: Any
    access: dict
    registered_source: dict | None


@dataclass
class HostContext:
    task: dict
    attempt: dict
    asset: dict
    registration: Any
    access: dict
    operation: dict
    intent: dict
    method_call: dict | None = None
    scopes: list[MethodAuthorization] | None = None
    knowbase_read: dict | None = None
    artifact_read: dict | None = None

    @property
    def identity(self) -> str:
        # The Attempt is evidence of who dispatched this logical action, not
        # an excuse to duplicate it after a worker restart or a new Attempt.
        return (
            model_intent_digest(self.intent)
            if is_probe_call(self.intent)
            else host_intent_digest(self.intent)
        )


class FormalHostCalls:
    def __init__(self, capabilities):
        self.capabilities = capabilities
        self.repo = capabilities.repo

    async def context(
        self,
        owner: str,
        task_id: str,
        attempt_id: str,
        *,
        caller: Literal["host", "model"] = "host",
        grants: TaskGrants | None = None,
        extraction_event: dict[str, Any] | None = None,
    ) -> HostContext:
        current = await self._resolve(
            owner,
            task_id,
            attempt_id,
            caller=caller,
            grants=grants,
            extraction_event=extraction_event,
            discovery=False,
        )
        if not isinstance(current, HostContext):
            raise CapabilityError("A discovery cannot authorize execution")
        return current

    async def probe_target(
        self, owner: str, task_id: str, attempt_id: str
    ) -> ProbeTarget:
        current = await self._resolve(
            owner,
            task_id,
            attempt_id,
            caller="model",
            grants=None,
            extraction_event=None,
            discovery=True,
        )
        if isinstance(current, ProbeTarget):
            return current
        return ProbeTarget(
            current.asset,
            current.registration,
            current.access,
            current.intent.get("registered_source"),
        )

    async def _resolve(
        self,
        owner: str,
        task_id: str,
        attempt_id: str,
        *,
        caller: Literal["host", "model"],
        grants: TaskGrants | None,
        extraction_event: dict[str, Any] | None,
        discovery: bool,
    ) -> HostContext | ProbeTarget:
        """Caller owns a transaction; lock the authoritative Task before its work."""
        task = await self.repo.get_task(task_id, owner_actor_id=owner, for_update=True)
        try:
            snapshot = host_snapshot(task)
        except ValueError as exc:
            raise CapabilityError("Formal execution snapshot is invalid") from exc
        if _driver(snapshot) != caller:
            raise CapabilityError(
                "Formal execution caller differs from its admitted test"
            )
        attempt = await self.repo.get_attempt(attempt_id, for_update=True)
        refs = attempt.get("refs") or {}
        step = frozen = child = None
        scopes = None
        draft, arguments, slot = snapshot.draft, snapshot.arguments, "direct"
        if snapshot.dependencies:
            from app.application.workbench.formal_orchestration import resolve_plan
            from app.application.workbench.formal_orchestration_execution import (
                step_call_key,
                step_context,
                step_identity,
            )

            if caller != "host":
                raise CapabilityError("Formal orchestration cannot use a model probe")
            _, step, frozen, arguments = await step_context(self.repo, task, attempt)
            if isinstance(snapshot, ConsumerPlan):
                from app.application.workbench.ordinary_expert_execution import (
                    check_execution,
                )

                await check_execution(
                    self.capabilities.formal_sources, owner, task, snapshot, grants
                )
            else:
                if isinstance(grants, frozenset):
                    raise CapabilityError(
                        "Execution permission cannot authorize composition"
                    )
                bindings = []
                live = await resolve_plan(
                    self.capabilities,
                    owner,
                    snapshot.draft,
                    snapshot.method_id,
                    bindings=bindings,
                    values=snapshot.arguments,
                    grants=grants,
                )
                if (
                    live != snapshot.dependencies
                    or tuple(bindings) != snapshot.bindings
                ):
                    raise CapabilityError("Formal dependency admission changed")
            draft, slot = (
                frozen.draft,
                execution_slot(snapshot, int(task["current_step"])),
            )
            if recursive_plan(snapshot):
                from app.application.workbench.formal_recursive_runtime import (
                    execution_scopes,
                    resolve_leaf,
                )

                child, _, _, _ = await resolve_leaf(self.repo, task, snapshot)
                scopes = await execution_scopes(self.repo, task, snapshot)
            else:
                child = await self.repo.call_by_key(
                    owner, str(task["session_id"]), step_call_key(task_id, slot)
                )
                root = await self.repo.call_by_key(
                    owner, str(task["session_id"]), "task:" + task_id
                )
                identity = step_identity(task, step, int(task["current_step"]))
                if (
                    child is None
                    or root is None
                    or child["id"] != refs.get("method_call_id")
                    or child["parent_call_id"] != root["id"]
                    or child["digest"] != digest(identity)
                    or any(child["detail"].get(k) != v for k, v in identity.items())
                ):
                    raise CapabilityError(
                        "Formal child method differs from its host plan"
                    )
        if (
            str(attempt["task_id"]) != task_id
            or str(task.get("active_attempt_id")) != attempt_id
            or attempt["status"] not in (AttemptState.CREATED, AttemptState.RUNNING)
            or refs.get("kind")
            != ("formal_orchestration_step" if step else "formal_method")
            or refs.get("snapshot_digest") != task["pack_digest"]
            or refs.get("slot") != slot
            or refs.get("permission_revocation")
            or task["state"] not in (TaskState.RUNNING, TaskState.WAITING)
            or task.get("cancel_requested_at")
        ):
            raise CapabilityError("Formal host Attempt no longer owns the operation")
        session_id = str(task["session_id"])
        session = await self.repo.get_session(session_id, owner_actor_id=owner)
        if (
            str(session.get("active_task_id")) != task_id
            or session["wheel"] != "runtime"
        ):
            raise CapabilityError("Formal execution no longer owns this session")
        if isinstance(snapshot, ConsumerPlan):
            origin = snapshot.identity()
            if frozen is None or caller != "host":
                raise CapabilityError(
                    "Ordinary execution requires a confirmed host leaf"
                )
            probe = None
            subject = await self.repo.subject_of_actor(owner)
        else:
            request = await self._test_authority(owner, task_id, session_id, snapshot)
            subject = request.owner_subject
            probe = request.execution.model_probe
            origin = {
                "run_id": str(snapshot.run_id),
                "case_id": snapshot.case_id,
                "repetition": snapshot.repetition,
            }
        source = (
            (
                snapshot.execution_source(frozen, slot)
                if isinstance(snapshot, ConsumerPlan)
                else snapshot.execution_source(frozen)
            )
            if frozen
            else draft.source
        )
        if source is None:
            raise CapabilityError("Formal action has no licensed source")
        require_open_protocol(source.kind)
        host = {
            "task_id": task_id,
            "attempt_id": attempt_id,
            "snapshot_digest": task["pack_digest"],
            "slot": slot,
            "method_id": str(frozen.reference.method_id)
            if frozen
            else str(snapshot.method_id),
            **origin,
            "source_digest": source.fingerprint(),
        }
        if frozen is not None and child is not None:
            host.update(
                parent_method_id=str(snapshot.method_id),
                reference=frozen.reference.model_dump(mode="json"),
                method_call_id=child["id"],
                inputs_digest=digest(arguments),
            )
        if scopes is not None:
            from app.domain.workbench.formal_recursive import TREE_ADAPTER

            leaf = expanded_plan(snapshot).leaf_nodes[int(task["current_step"])]
            host.update(
                adapter=TREE_ADAPTER,
                path=list(leaf.path),
                parent_method_id=scopes[-1].method_id,
                parent_method_call_id=refs["parent_method_call_id"],
                root_method_call_id=refs["root_method_call_id"],
            )
        if (
            step is not None
            and frozen is not None
            and child is not None
            and source.is_instruction
        ):
            if not self.capabilities.instruction_service:
                raise CapabilityError("Isolated instruction execution is unavailable")
            from app.application.workbench.instruction_leaf import leaf_input

            svc = await self.capabilities.instruction_service(
                self.capabilities.formal_sources, owner
            )
            (
                _,
                asset,
                quote,
                registration,
                requirement,
                operation,
                binding,
            ) = await leaf_input(
                svc, owner, task, attempt, snapshot, frozen, child, arguments
            )
            access = {"requirement": requirement, "operation_digest": digest(operation)}
            intent = {
                "formal_host": host,
                "execution_kind": "formal_instruction",
                "source_asset_id": str(source.asset_id) if source.asset_id else None,
                **(
                    {"registered_source": source.model_dump(mode="json")}
                    if source.is_registered
                    else {}
                ),
                "revision": asset["revision"],
                "connection_id": None,
                "connection_name": asset["name"],
                "account_label": quote["provider"],
                "purpose": requirement["data_transfer"]["purpose"],
                "tool": registration.descriptor(),
                "arguments": arguments,
                "access": access,
                "operation": operation,
                "instruction_quote": quote,
                "artifact_read_digest": digest(binding),
            }
            return HostContext(
                task,
                attempt,
                asset,
                registration,
                access,
                operation,
                intent,
                child,
                scopes=scopes,
                artifact_read=binding,
            )
        if step is not None:
            validate_values(direct_procedure(draft).inputs, arguments)
            if len(draft.definition.access_requirements) != 1:
                raise CapabilityError(
                    "Formal leaves require one exact operation permission"
                )
        elif isinstance(snapshot, ConsumerPlan):
            raise CapabilityError("Ordinary tasks require a frozen method step")
        elif caller == "host":
            check_host_inputs(snapshot)
        else:
            bounded_json(snapshot.arguments)
            procedure = probe_procedure(snapshot)
            if snapshot.program_excerpt:
                if not discovery:
                    try:
                        arguments = program_arguments(snapshot, extraction_event)
                    except ValueError as exc:
                        raise Forbidden(str(exc)) from exc
            else:
                validate_values(procedure.inputs, snapshot.arguments)
            if (
                len(snapshot.draft.definition.access_requirements) != 1
                or probe != snapshot.model_probe
            ):
                raise CapabilityError(
                    "Model probe limits or permissions differ from its test"
                )
        source_owner, source_subject, source = (
            await self.capabilities.formal_sources.registry.leaf_source_authority(
                owner,
                subject,
                snapshot.reference,
                frozen.reference,
                source,
                temporary=snapshot.temporary,
            )
            if isinstance(snapshot, ConsumerPlan) and frozen is not None
            else (owner, subject, source)
        )
        if not await self.capabilities.formal_sources._source(
            source_owner, source_subject, source
        ):
            raise CapabilityError("Source execution rights have not been verified")
        asset = await self.capabilities.formal_sources.registry.execution_asset(
            source_owner, source
        )
        if asset.get("detail", {}).get("paired") and source_owner != owner:
            raise CapabilityError(
                "A personal Link device cannot be delegated to another user"
            )
        registration = live_registration(draft, asset)
        policy = self.capabilities.operations.formal_policy(registration, caller=caller)
        if (
            source.kind in ("skill_script", "registered_script")
            and self.capabilities.script_executor is None
        ):
            raise CapabilityError("Isolated script execution is unavailable")
        if (
            isinstance(snapshot, ConsumerPlan)
            and snapshot.policies.get(slot) != policy.policy_digest
        ):
            raise CapabilityError(
                "Operation policy changed since the owner confirmed this plan"
            )
        tool = registration.descriptor()
        access = {
            "requirement": draft.definition.access_requirements[0].model_dump(
                mode="json"
            ),
            "operation_digest": policy.policy_digest,
        }
        originals = ()
        if isinstance(snapshot, FormalTaskSnapshot) and snapshot.originals:
            originals = snapshot.originals
            from app.application.workbench.program_inbox import check_formal_assignment

            if str(source_owner) != str(owner) or source.kind != "registered_script":
                raise CapabilityError(
                    "Originals require the author's registered program"
                )
            await check_formal_assignment(
                self.capabilities, owner, task_id, snapshot, arguments
            )
        if isinstance(snapshot, FormalTaskSnapshot) and snapshot.program_excerpt:
            from app.application.workbench.method_access import check_access

            check_access(access, policy)
            if source.kind != "registered_script" or policy.tariff.quote() != (
                refs.get("formal_model_probe") or {}
            ).get("script_quote"):
                raise CapabilityError("Program or reviewed execution price changed")
            if discovery:
                await self.repo.program_epoch(
                    source_owner, asset["program"], task_id=task["id"]
                )
                await pinned_image(
                    self.capabilities, owner, source_owner, asset["program"]
                )
                return ProbeTarget(
                    asset, registration, access, source.model_dump(mode="json")
                )
        decision = authorize_operation(
            registration,
            arguments,
            paired=asset.get("detail", {}).get("paired"),
            operations=self.capabilities.operations,
            method=True,
            direct=caller == "host",
            access=access,
            operation_digest=policy.policy_digest,
        )
        if source.kind == "service_function":
            if (
                not self.capabilities.data_function
                or (caller != "host" and source.entry != "read_method_input")
                or policy.read_result_id_field
                or policy.effect != "read"
                or policy.operation != source.entry
            ):
                raise CapabilityError("Missing reviewed host data-query policy")
            if source.entry != "read_method_input" and not any(
                r.resource_role == "scope" and r.argument_path == ("scope",)
                for r in policy.resources
            ):
                raise CapabilityError("Data queries require a declared data scope")
        if not decision.requires_approval:
            raise CapabilityError("Formal external operations require exact approval")
        knowbase_read = None
        if source.kind == "service_function" and source.entry == "read_method_input":
            from app.application.workbench.knowbase_method_read import read_binding

            material = arguments.get("material_id")
            if (
                policy.effect != "read"
                or not any(
                    r.resource_role == "material"
                    and r.argument_path == ("material_id",)
                    for r in policy.resources
                )
                or not any(
                    r["resource_role"] == "material" and r["values"] == [material]
                    for r in decision.operation["resources"]
                )
            ):
                raise CapabilityError(
                    "KnowBase requires an exact reviewed material read"
                )
            knowbase_read = await read_binding(
                self.repo,
                task,
                snapshot,
                arguments,
                access["requirement"]["data_transfer"]["purpose"],
                child,
                scopes,
            )
        intent = {
            "execution_kind": host_kind(source),
            "formal_host": host,
            "source_asset_id": str(source.asset_id) if source.asset_id else None,
            **(
                {"registered_source": source.model_dump(mode="json")}
                if source.kind in ("registered_script", "service_function")
                else {}
            ),
            **(
                {"registered_source_owner": str(source_owner)}
                if source.kind == "registered_script"
                else {}
            ),
            "connection_id": None
            if source.kind in ("skill_script", "registered_script", "service_function")
            else asset["id"],
            "revision": asset["revision"],
            "connection_name": asset["name"],
            "account_label": asset["detail"].get("account_label", ""),
            "purpose": access["requirement"]["data_transfer"]["purpose"],
            "tool": tool,
            "arguments": arguments,
            "operation": decision.operation,
            "access": access,
        }
        if knowbase_read and isinstance(snapshot, ConsumerPlan):
            pin = snapshot.materials[slot]
            if (str(pin.material_id), pin.version_no) != (
                knowbase_read["material_id"],
                knowbase_read["version_no"],
            ):
                raise CapabilityError(
                    "Read arguments differ from the confirmed material version"
                )
            intent["material_sha256"] = pin.sha256
        if source.kind == "registered_script":
            await self.repo.program_epoch(
                source_owner, asset["program"], task_id=task["id"]
            )
            image = await pinned_image(
                self.capabilities, owner, source_owner, asset["program"]
            )
            admit_program_input(
                asset["program"], arguments, image, entry_key=source.entry
            )
            if originals:
                intent["program_files"] = [o.program_file() for o in originals]
            if image:
                intent["program_image"] = image.model_dump(mode="json")
        if source.kind in ("skill_script", "registered_script"):
            intent["script_quote"] = decision.operation["script_quote"]
        if source.kind == "service_function":
            from app.application.workbench.scoped_data_functions import run_ref

            intent["function_arguments"] = dict(arguments)
            if arguments.get("scope") == "run":
                intent["function_arguments"]["run"] = await run_ref(self.repo, task)
        artifact_read = None
        if (
            self.capabilities.task_outputs_url
            and asset["detail"].get("url") == self.capabilities.task_outputs_url
            and source.entry == TASK_OUTPUT_TOOL
        ):
            from app.application.workbench.task_output_reader import (
                read_binding as output_binding,
            )

            if policy.effect != "read" or not any(
                r.resource_role == "task" and r.argument_path == ("task_id",)
                for r in policy.resources
            ):
                raise CapabilityError(
                    "Task output reads require a reviewed task resource"
                )
            artifact_read = await output_binding(
                self.repo,
                task,
                snapshot,
                arguments,
                access["requirement"]["data_transfer"],
                child=child,
                attempt=attempt,
            )
        elif child is not None:
            from app.application.workbench.artifact_read_authority import planned_read

            artifact_read = await planned_read(
                self.repo,
                task,
                snapshot,
                child,
                attempt,
                arguments,
                access["requirement"]["data_transfer"],
            )
        if artifact_read:
            intent["artifact_read_digest"] = digest(artifact_read)
        return HostContext(
            task,
            attempt,
            asset,
            registration,
            access,
            decision.operation,
            intent,
            child,
            scopes,
            knowbase_read,
            artifact_read,
        )

    async def _test_authority(
        self, owner: str, task_id: str, session_id: str, snapshot: FormalTaskSnapshot
    ) -> FormalMethodExecutionRequest:
        run = await self.repo.test_run_for_task(task_id)
        if (
            run is None
            or str(run["run_id"]) != str(snapshot.run_id)
            or run.get("caller") != "knowlab"
            or run.get("status")
            in ("passed", "failed", "error", "timeout", "cancelled")
            or run.get("cancel_requested_at")
        ):
            raise CapabilityError("Formal Task has no active test execution")
        try:
            request = FormalMethodExecutionRequest.model_validate(run["request"])
        except ValueError as exc:
            raise CapabilityError("Formal execution request is invalid") from exc
        if (
            request.fingerprint() != snapshot.request_digest
            or run["digest"] != snapshot.request_digest.removeprefix("sha256:")
            or str(request.run_id) != str(snapshot.run_id)
            or request.method_id != snapshot.method_id
            or request.draft != snapshot.draft
            or request.owner_subject != run["owner_subject"]
            or await self.repo.actor_for_subject(request.owner_subject) != owner
        ):
            raise CapabilityError("Formal snapshot differs from its accepted request")
        validation = await self.repo.formal_validation(owner, str(snapshot.run_id))
        if (
            validation is None
            or validation["caller"] != run["caller"]
            or FormalMethodValidationRequest.model_validate(validation["request"])
            != request.admission_request()
            or validation["request_digest"]
            != digest(
                request.admission_request().model_dump(mode="json", by_alias=True)
            )
            or validation["result"].get("status") != "pending"
        ):
            raise CapabilityError("Formal execution lacks its exact pending admission")
        cases = await self.repo.list_test_cases(str(snapshot.run_id))
        persisted = [
            c
            for c in cases
            if c["case_id"] == case_key(snapshot.case_id, snapshot.repetition)
            and str(c.get("task_id")) == task_id
            and str(c.get("session_id")) == session_id
            and not c.get("result")
        ]
        case = next(
            (c for c in request.execution.suite.cases if c.case_id == snapshot.case_id),
            None,
        )
        if (
            len(persisted) != 1
            or case is None
            or case.caller != snapshot.caller
            or case.input.model_prompt != snapshot.model_prompt
            or case.input.program_excerpt != snapshot.program_excerpt
            or not snapshot.matches_originals(request.execution)
            or not 1 <= snapshot.repetition <= case.repetitions
            or digest(case.input.values) != digest(snapshot.arguments)
        ):
            raise CapabilityError("Formal Task is not its persisted case repetition")
        return request

    async def request(
        self,
        owner: str,
        task_id: str,
        attempt_id: str,
        *,
        model: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        grants = (
            {}
            if model is not None
            else await self.capabilities.formal_sources.registry.task_grants(
                task_id, owner=owner, replay_attempt=attempt_id
            )
        )
        async with self.repo.transaction():
            task = await self.repo.get_task(
                task_id, owner_actor_id=owner, for_update=True
            )
            attempt = await self.repo.get_attempt(attempt_id, for_update=True)
            snapshot = host_snapshot(task)
            caller = "model" if model is not None else "host"
            if _driver(snapshot) != caller:
                raise CapabilityError("This test requires its own caller entry")
            slot = (
                execution_slot(snapshot, int(task["current_step"]))
                if snapshot.dependencies
                else "direct"
            )
            key = (
                model_call_key(task_id)
                if model is not None
                else host_call_key(task_id, slot)
            )
            refs = attempt.get("refs") or {}
            if (
                str(attempt["task_id"]) != task_id
                or str(task.get("active_attempt_id")) != attempt_id
                or refs.get("kind")
                != (
                    "formal_orchestration_step"
                    if snapshot.dependencies
                    else "formal_method"
                )
                or refs.get("slot") != slot
                or refs.get("snapshot_digest") != task.get("pack_digest")
            ):
                raise CapabilityError(
                    "Formal host Attempt no longer owns the operation"
                )
            await self.repo.recover_calls(owner, str(task["session_id"]))
            existing = await self.repo.call_by_key(owner, str(task["session_id"]), key)
            if existing:
                # Returning persisted facts does not require renewed authority.
                # It must never create another operation after source revocation,
                # expiry, an uncertain dispatch, or an Attempt replacement.
                try:
                    host_snapshot(task)
                except ValueError as exc:
                    raise CapabilityError("Formal execution snapshot changed") from exc
                host = probe_context(existing["detail"])
                if (
                    existing["origin"] != "managed"
                    or existing["detail"].get("execution_kind")
                    not in (
                        (
                            ("formal_script",)
                            if isinstance(snapshot, FormalTaskSnapshot)
                            and snapshot.program_excerpt
                            else ("formal_probe",)
                        )
                        if model is not None
                        else (
                            "formal_function",
                            "formal_mcp",
                            "formal_a2a",
                            "formal_script",
                            "formal_instruction",
                        )
                    )
                    or (
                        model is not None
                        and (
                            existing["detail"].get("invocation")
                            != model["invocation"].snapshot()
                            or digest(existing["detail"].get("extraction_event"))
                            != digest(model.get("extraction_event"))
                        )
                    )
                    or str(existing.get("task_id")) != task_id
                    or host.get("task_id") != task_id
                    or host.get("slot") != slot
                    or host.get("snapshot_digest") != task["pack_digest"]
                ):
                    raise Forbidden("Host logical action was reused for different work")
                if snapshot.dependencies:
                    from app.domain.workbench.formal_host import validate_host_call

                    validate_host_call(task, attempt, existing)
                return public_call(existing)
            from app.application.workbench.commission_control import (
                ScheduleChanged,
                held,
            )

            if held(task):
                if model is None:
                    raise ScheduleChanged()
                raise CapabilityError("The owner paused this execution")
            context = await self.context(
                owner,
                task_id,
                attempt_id,
                caller=caller,
                grants=grants,
                extraction_event=model.get("extraction_event") if model else None,
            )
            if model is not None:
                from app.application.workbench.formal_model_calls import (
                    bind_model_intent,
                )

                bind_model_intent(context, model)
            session_id = str(context.task["session_id"])
            await self.repo.recover_calls(owner, session_id)
            existing = await self.repo.call_by_key(owner, session_id, key)
            if existing:
                if (
                    existing["digest"] != context.identity
                    or existing["origin"] != "managed"
                ):
                    raise Forbidden("Host logical action was reused for different work")
                return public_call(existing)
            if context.task["state"] != TaskState.RUNNING or context.task.get(
                "active_interaction_id"
            ):
                raise CapabilityError(
                    "Resolve the existing interaction before requesting an operation"
                )
            root = await root_call(self.repo, context.task)
            prior_authority = await self.repo.method_authorization(
                owner, root["id"], lock=True
            )
            if prior_authority and (
                context.method_call is None or prior_authority["revoked"]
            ):
                raise CapabilityError(
                    "Formal action already has an authorization history"
                )
            call_id = str(uuid.uuid4())
            operation = context.operation
            quote = context.intent.get("script_quote")
            model_quote = context.intent.get("instruction_quote")
            approved_dispatch = None
            from app.application.workbench.business_actions import (
                decision_basis,
                dispatch_decision,
            )

            approval_ref, approval_reason = await dispatch_decision(
                self.repo, snapshot, context
            )
            if model is None and approval_ref:
                from app.application.workbench.approved_dispatch import check_control

                await check_control(
                    self.repo, owner, {"task_id": task_id, "attempt_id": attempt_id}
                )
                call = await self.repo.add_call(
                    {
                        "id": call_id,
                        "owner_actor_id": owner,
                        "session_id": session_id,
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "parent_call_id": context.method_call["id"]
                        if context.method_call
                        else root["id"],
                        "kind": "tool",
                        "origin": "managed",
                        "call_key": key,
                        "registration_id": context.registration.tool_id,
                        "registration_digest": context.registration.descriptor_digest,
                        "source_asset_id": context.intent["source_asset_id"],
                        "connection_id": context.intent["connection_id"],
                        "interaction_id": None,
                        "digest": context.identity,
                        "status": "dispatching",
                        "detail": dict(context.intent),
                    }
                )
                if call["id"] != call_id:
                    raise CapabilityError("Formal action was concurrently created")
                intent = await self.authorize(
                    owner, call, context, approval_ref=approval_ref
                )
                await self.repo.update_call(owner, call_id, "dispatching", intent)
                if intent.get("script_quote"):
                    from app.application.workbench.script_budget import reserve

                    await reserve(self.repo, owner, call_id, intent["script_quote"])
                extra_refs: dict[str, Any] = {
                    "capability_call_id": call_id,
                    "business_approval_ref": approval_ref,
                }
                await self.repo.update_attempt(
                    attempt_id,
                    refs={**(context.attempt.get("refs") or {}), **extra_refs},
                )
                call = {
                    **call,
                    "detail": intent,
                    "dispatch_revision": task["control_revision"],
                }
                approved_dispatch = (call, context.asset, intent, context.knowbase_read)
            else:
                opened = await Ledger(self.repo).open_interaction(
                    task_id,
                    attempt_id=attempt_id,
                    kind="tool_approval",
                    waiting_reason=WaitingReason.APPROVAL,
                    subject_digest=context.identity,
                    ttl=timedelta(minutes=15),
                    prompt=InteractionPrompt(
                        title="确认本步骤的模型外发与费用"
                        if model_quote
                        else "批准隔离脚本及费用"
                        if quote
                        else "确认正式方法的外部操作",
                        question=(
                            f"将所示输入和本方法指令发至 {operation['data_transfer']['destination']}，由 {model_quote['provider']} 的 {model_quote['model']} 处理一次，费用上限 {model_quote['maximum']} {model_quote['currency']}。"
                            if model_quote
                            else (
                                "仅扣隔离模拟账户，不发生真实收付款。"
                                if quote["payment"] == "simulation"
                                else ""
                            )
                            + f"在 {quote['environment']} 执行本次脚本。容器每运行一秒收取 {quote['per_container_second']} {quote['currency']}，本次根预算最多预留 {quote['maximum']} {quote['currency']}。启动前免费，失败或取消按已运行时间结算。"
                            if quote
                            else "请核对产物版本、输出字段、用途和接收方法链。批准即允许沿所示调用链仅传递这些字段，并执行这一次操作。"
                            if context.artifact_read
                            and "return_to" not in context.artifact_read
                            else "请核对来源任务、产物版本、字段与接收入口。批准即允许本次方法读取所示字段并把结果返回给该入口。"
                            if context.artifact_read
                            else "请核对本次账号、用途、资源范围和完整参数。仅批准这一次操作，不授予委派或后续操作权限。"
                        ),
                        options=[
                            {"value": "accept", "label": "仅允许这次"},
                            {"value": "decline", "label": "拒绝"},
                        ],
                        subject={
                            "approval_kind": "business",
                            "approval_reason": approval_reason,
                            **decision_basis(snapshot, context),
                            "capability_call_id": call_id,
                            "connection": context.asset["name"],
                            **(
                                {
                                    "registered_source": context.intent[
                                        "registered_source"
                                    ]
                                }
                                if "registered_source" in context.intent
                                else {}
                            ),
                            "account": context.intent["account_label"],
                            "purpose": context.intent["purpose"],
                            "tool": context.intent["tool"]["name"],
                            **(
                                {"artifact_read": context.artifact_read}
                                if context.artifact_read
                                else {}
                            ),
                            "arguments": context.intent["arguments"],
                            **(
                                {"program_files": context.intent["program_files"]}
                                if "program_files" in context.intent
                                else {}
                            ),
                            **(
                                {
                                    "instruction_quote": model_quote,
                                    "data_transfer": operation["data_transfer"],
                                }
                                if model_quote
                                else {}
                            ),
                            **(
                                {
                                    "script_quote": quote,
                                    "data_transfer": context.access["requirement"][
                                        "data_transfer"
                                    ],
                                }
                                if quote
                                else {}
                            ),
                            "operation": {
                                k: operation[k]
                                for k in (
                                    "capability_ref",
                                    "version",
                                    "operation",
                                    "effect",
                                    "resources",
                                )
                            },
                        },
                    ),
                )
                call = await self.repo.add_call(
                    {
                        "id": call_id,
                        "owner_actor_id": owner,
                        "session_id": session_id,
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "parent_call_id": context.method_call["id"]
                        if context.method_call
                        else root["id"],
                        "kind": "tool",
                        "origin": "managed",
                        "call_key": key,
                        "registration_id": context.registration.tool_id,
                        "registration_digest": context.registration.descriptor_digest,
                        "source_asset_id": context.intent["source_asset_id"],
                        "connection_id": context.intent["connection_id"],
                        "interaction_id": opened["interaction_id"],
                        "digest": context.identity,
                        "status": "awaiting_approval",
                        "detail": {**context.intent, "approval_token": opened["token"]},
                    }
                )
                if call["id"] != call_id:
                    raise CapabilityError("Formal action was concurrently created")
                await self.repo.update_attempt(
                    attempt_id,
                    refs={
                        **(context.attempt.get("refs") or {}),
                        "capability_call_id": call_id,
                        **(
                            {
                                "formal_model_probe": {
                                    **(context.attempt.get("refs") or {}).get(
                                        "formal_model_probe", {}
                                    ),
                                    "invocation_key": model["invocation"].key,
                                    "call_id": call_id,
                                }
                            }
                            if model is not None
                            else {}
                        ),
                    },
                )
        if approved_dispatch is not None:
            d_call, d_asset, d_intent, d_kb = approved_dispatch
            return await self.capabilities.delivery.send(
                owner, d_call, d_asset, d_intent, d_kb
            )
        return public_call(await self.repo.capability_call(owner, call["id"]))

    @staticmethod
    def pending_invocation(
        task: dict[str, Any], call: dict[str, Any]
    ) -> dict[str, Any]:
        intent = call["detail"]
        is_model = is_probe_call(intent)
        host = probe_context(intent)
        if (
            intent.get("execution_kind")
            not in (
                "formal_function",
                "formal_mcp",
                "formal_a2a",
                "formal_script",
                "formal_instruction",
                "formal_probe",
            )
            or str(task["id"]) != host.get("task_id")
            or str(call["task_id"]) != host.get("task_id")
            or str(call["attempt_id"]) != host.get("attempt_id")
            or call["call_key"]
            != (
                model_call_key(host["task_id"])
                if is_model
                else host_call_key(host["task_id"], host.get("slot", "direct"))
            )
        ):
            raise Forbidden("Formal action has no trusted host identity")
        if (
            str(task.get("active_attempt_id")) != host["attempt_id"]
            or task["state"] != TaskState.WAITING
            or str(task.get("active_interaction_id")) != str(call["interaction_id"])
            or task.get("cancel_requested_at")
        ):
            raise CapabilityError("Formal approval no longer belongs to active work")
        return host

    async def approval_context(
        self,
        owner: str,
        call: dict[str, Any],
        host: dict[str, Any],
        *,
        grants: TaskGrants | None = None,
    ) -> HostContext:
        is_model = is_probe_call(call["detail"])
        context = await self.context(
            owner,
            host["task_id"],
            host["attempt_id"],
            caller="model" if is_model else "host",
            extraction_event=call["detail"].get("extraction_event"),
            grants=grants,
        )
        if is_model:
            from app.application.workbench.formal_model_calls import (
                FormalModelCalls,
                bind_model_intent,
            )

            model = await FormalModelCalls(self.capabilities).existing_model(
                owner, call
            )
            bind_model_intent(context, model)
        if (
            context.identity != call["digest"]
            or digest(context.intent)
            != digest(
                {k: v for k, v in call["detail"].items() if k != "approval_token"}
            )
            or probe_context(context.intent) != host
            or call["source_asset_id"] != context.intent["source_asset_id"]
            or call["connection_id"] != context.intent["connection_id"]
            or call["registration_id"] != context.registration.tool_id
            or call["registration_digest"] != context.registration.descriptor_digest
        ):
            raise CapabilityError(
                "Formal action changed; existing approval cannot authorize it"
            )
        return context

    async def decide(
        self, owner: str, peek: dict[str, Any], body: ActionDecision
    ) -> dict[str, Any]:
        if getattr(body, "remember_read", False):
            raise CapabilityError("This formal action requires an exact approval")
        grants = {}
        if body.decision == "accept" and peek["status"] == "awaiting_approval":
            grants = await self.capabilities.formal_sources.registry.task_grants(
                str(peek["task_id"]), owner=owner
            )
        async with self.repo.transaction():
            # The lock order agrees with request/cancel: Task before Attempt/call.
            task = await self.repo.get_task(
                str(peek["task_id"]), owner_actor_id=owner, for_update=True
            )
            call = await self.repo.capability_call(owner, peek["id"], lock=True)
            from app.application.workbench.business_approval import business_response

            response = await business_response(self.repo, owner, call, body)
            if response is None:
                return public_call(call)
            host = self.pending_invocation(task, call)
            intent = call["detail"]
            context = None
            if body.decision == "accept":
                context = await self.approval_context(owner, call, host, grants=grants)
            await Ledger(self.repo).respond_interaction(
                call["interaction_id"],
                token=body.token,
                response=response,
                target_state_version=body.target_state_version,
                owner_actor_id=owner,
                subject_digest=body.subject_digest,
            )
            if context:
                from app.application.workbench.artifact_read_authority import (
                    authorize_dispatch,
                )

                resource = await authorize_dispatch(
                    self.repo, task, call, context.artifact_read, context.scopes
                )
                intent = await self.authorize(owner, call, context, resource)
            await Ledger(self.repo).transition(
                host["task_id"],
                TaskState.RUNNING,
                reason={"resume_active_attempt": host["attempt_id"]},
            )
            status = "declined"
            if context:
                status = (
                    "dispatching"
                    if intent.get("execution_kind") == "formal_instruction"
                    else "pending_dispatch"
                )
            await self.repo.update_call(owner, call["id"], status, intent)
            if context and intent.get("script_quote"):
                from app.application.workbench.script_budget import reserve

                await reserve(self.repo, owner, call["id"], intent["script_quote"])
            if context and intent.get("execution_kind") == "formal_instruction":
                attempt = await self.repo.get_attempt(
                    host["attempt_id"], for_update=True
                )
                refs = attempt["refs"]
                await self.repo.update_attempt(
                    host["attempt_id"],
                    refs={
                        **refs,
                        "instruction_unit": {
                            **refs["instruction_unit"],
                            "approved_at": datetime.now(UTC).isoformat(),
                        },
                    },
                )
                session = await self.repo.get_session(str(task["session_id"]))
                await self.repo.enqueue_command(
                    session_id=str(task["session_id"]),
                    sandbox_id=str(session["sandbox_id"]),
                    kind="task.drive",
                    payload={"task_id": host["task_id"]},
                )
        if status == "pending_dispatch":
            return await self.capabilities.delivery.dispatch_approved(owner, call["id"])
        return public_call(await self.repo.capability_call(owner, call["id"]))

    async def authorize(
        self,
        owner: str,
        call: dict[str, Any],
        context: HostContext,
        resource: dict[str, Any] | None = None,
        *,
        approval_ref: str | None = None,
    ) -> dict[str, Any]:
        """An authenticated owner approved this exact action in this transaction."""
        root = await root_call(self.repo, context.task)
        recipient = context.method_call["id"] if context.method_call else root["id"]
        if recipient != call["parent_call_id"]:
            raise Forbidden("Formal action parent changed")
        raw = await self.repo.method_authorization(owner, root["id"], lock=True)
        current = MethodAuthorization.model_validate(raw) if raw else None
        if current and (context.method_call is None or current.revoked):
            raise CapabilityError(
                "Formal action authority was already confirmed or revoked"
            )
        if approval_ref:
            from app.application.workbench.business_actions import (
                approval_deadline,
                dispatch_decision,
            )

            snapshot = host_snapshot(context.task)
            valid, _ = await dispatch_decision(self.repo, snapshot, context)
            if call["interaction_id"] or resource or valid != approval_ref:
                raise CapabilityError(
                    "This decision cannot authorize the requested action"
                )
            expiry = approval_deadline(context.task, snapshot)
        else:
            interaction = await self.repo.get_interaction(str(call["interaction_id"]))
            expiry = interaction["expires_at"]
        if context.scopes:
            expiry = min(expiry, context.scopes[0].expires_at)
        snapshot = host_snapshot(context.task)
        if isinstance(snapshot, ConsumerPlan):
            from app.application.workbench.execution_permissions import check_scope

            expiry = min(
                expiry, await check_scope(self.repo, owner, context.task, snapshot)
            )
        if expiry <= datetime.now(UTC):
            raise CapabilityError("Formal action approval expired")
        declared = context.access["requirement"]
        exact = AccessRequirement.model_validate(
            {
                **declared,
                "operations": [context.operation["operation"]],
                "resources": context.operation["resources"],
                "data_transfer": {
                    **declared["data_transfer"],
                    "argument_fields": sorted(context.intent["arguments"]),
                },
            }
        )
        host = probe_context(context.intent)
        grant = PermissionGrant(
            grant_id=digest([call["id"], call["digest"], approval_ref])
            if approval_ref
            else digest([call["id"], call["digest"]]),
            confirmation_context=host["snapshot_digest"],
            **grant_binding(
                context.registration.source,
                context.asset["id"],
                context.asset["revision"],
            ),
            operation_digest=context.access["operation_digest"],
            requirement=exact,
            delegable=False,
            recipient_call_id=recipient,
            expires_at=expiry,
            method_ids=(host["method_id"],),
        )
        authorization = MethodAuthorization(
            call_id=root["id"],
            revision=current.revision + 1 if current else 1,
            parent_call_id=None,
            parent_revision=None,
            method_id=current.method_id
            if context.scopes and current
            else host.get("parent_method_id", host["method_id"]),
            revoked=False,
            expires_at=current.expires_at
            if context.scopes and current
            else max(current.expires_at, expiry)
            if current
            else expiry,
            grants=(*(current.grants if current else ()), grant),
        )
        await self.repo.save_method_authorization(
            owner,
            str(context.task["session_id"]),
            authorization.model_dump(mode="json"),
            previous=current.revision if current else 0,
        )
        parent_authorization = None
        if context.method_call is not None:
            from uuid import UUID

            if await self.repo.method_authorization(owner, recipient, lock=True):
                raise CapabilityError(
                    "Formal child already has an authorization history"
                )
            parent_authorization = authorization
            authorization = delegate(
                authorization,
                call_id=UUID(recipient),
                method_id=host["method_id"],
                requirements=(grant,),
            ).model_copy(update={"expires_at": expiry})
            await self.repo.save_method_authorization(
                owner,
                str(context.task["session_id"]),
                authorization.model_dump(mode="json"),
                previous=0,
            )
        scope_evidence = {}
        if context.scopes is not None:
            from app.application.workbench.formal_recursive_runtime import (
                execution_scopes,
            )

            snapshot = host_snapshot(context.task)
            scopes = await execution_scopes(self.repo, context.task, snapshot)
            scope_evidence = {
                "scope_authorizations": [s.model_dump(mode="json") for s in scopes],
                "call_path": host["path"],
                "authority_source": "owner_exact_leaf",
            }
        await self.repo.append_event(
            session_id=str(context.task["session_id"]),
            task_id=str(context.task["id"]),
            attempt_id=str(context.attempt["id"]),
            kind="task",
            event_type="method/permissionsConfirmed",
            payload={
                "authorization": authorization.model_dump(mode="json"),
                **scope_evidence,
                **({"artifact_read_digest": digest(resource)} if resource else {}),
                "context": host["snapshot_digest"],
                **(
                    {
                        "authority_source": "consumer_action",
                        "business_approval_ref": approval_ref,
                    }
                    if approval_ref
                    else {"interaction_id": str(call["interaction_id"])}
                ),
                "action_digest": call["digest"],
                **(
                    {
                        "parent_authorization": parent_authorization.model_dump(
                            mode="json"
                        )
                    }
                    if parent_authorization
                    else {}
                ),
            },
        )
        return {
            **call["detail"],
            **({"business_approval_ref": approval_ref} if approval_ref else {}),
            "authorization": {
                "call_id": str(authorization.call_id),
                "revision": authorization.revision,
            },
        }
