"""Resolve an ordinary user's exact script or instruction and price its isolated execution."""

from app.application.workbench.method_access import check_requirement
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.formal_adapter import script_registration
from app.domain.workbench.formal_method_admission_generated import (
    FormalMethodDraft,
)


async def local_tool_quote(
    service,
    owner,
    subject,
    task,
    node,
    values,
    pending,
    *,
    models,
    reviewer=False,
    root_ref=None,
    temporary=False,
):
    methods = service.formal_registry.methods
    proc = node.definition.procedure
    impl = proc.implementation
    source_owner, source_subject, source = await methods.registry.leaf_source_authority(
        owner, subject, root_ref, node.reference, impl, temporary=temporary
    )
    fields = sorted(values.keys() | pending.keys())
    if source.is_instruction:
        if (
            proc.max_model_turns != 1
            or node.definition.access_requirements
            or node.definition.what_requires_approval
            or impl.requirement_ids
        ):
            raise CapabilityError("Only a single isolated inference is supported")
        await methods.instruction_source(source_owner, source_subject, source)
        route = models.route(reviewer)
        return source, {
            "currency": route["currency"],
            "maximum": route["maximum"],
            "basis": digest(route),
            "provider": route["provider"],
            "model": route["model"],
            "destination": route["base_url"] + "/responses",
            "fields": fields,
            **({"family": route["family"]} if route.get("family") else {}),
            "credential_id": route["credential_id"],
            "model_source": route["model_source"],
        }
    draft = FormalMethodDraft(
        definition=node.definition, source=source, allowed_callers=("host",)
    )
    policy = methods.operations.formal_policy(script_registration(draft))
    requirements = node.definition.access_requirements
    if len(requirements) != 1 or not set(fields) <= set(
        requirements[0].data_transfer.argument_fields
    ):
        raise CapabilityError("Missing exact script permission")
    check_requirement(requirements[0], policy, None if pending else values)
    tariff = policy.tariff.quote()
    return source, {
        "maximum": tariff["maximum"],
        "currency": tariff["currency"],
        "basis": policy.policy_digest,
        "_policy": policy,
        "payment": tariff["payment"],
        "per_container_second": tariff["per_container_second"],
        "maximum_seconds": tariff["maximum_seconds"],
    }
