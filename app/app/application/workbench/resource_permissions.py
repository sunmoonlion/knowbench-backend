"""The original task, accepted steps and resource versions define each decision."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.workbench.execution_plan import display_for_task
from app.application.workbench.method_access import declared_access
from app.application.workbench.method_authorizations import (
    confirm_method_permissions,
    permission_status,
)
from app.application.workbench.method_capabilities import selection_issues, step_scope
from app.domain.workbench.capabilities import (
    CapabilityError,
    digest,
    external_account,
    tool_key,
)
from app.domain.workbench.errors import IdempotencyConflict, StaleStateVersion
from app.domain.workbench.method_authorization import METHOD_SCOPE_HOURS
from app.domain.workbench.method_capabilities import (
    matches_skill,
    matches_tool,
)
from app.domain.workbench.packs import StepContract
from app.domain.workbench.resource_delegation import DelegationOption
from app.domain.workbench.resource_permissions import (
    ResourceChoice,
    ResourceDecision,
    ResourceOption,
    ResourcePage,
    ResourcePath,
    ResourceReceipt,
    ResourceRequest,
)
from app.domain.workbench.skill_dependencies import SkillDependency, SkillOperations
from app.domain.workbench.states import TASK_TERMINAL

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


def active_bindings(rows):
    return {
        context: entry for row in rows for context, entry in row["bindings"].items()
    }


def task_choice(entry):
    return ResourceChoice.model_validate(
        {key: entry[key] for key in ("tools", "skills", "delegations")}
    )


def _available(
    service: Capabilities, scope: dict[str, Any], assets: list[dict[str, Any]]
) -> tuple[
    list[ResourceOption],
    dict[str, tuple[dict[str, Any], dict[str, Any]]],
    SkillOperations,
]:
    requirements = scope["requirements"]
    reviewed = SkillOperations(service.operations, assets)
    by_tool = {}
    options = []
    for asset in assets:
        if asset["kind"] == "skill" and matches_skill(requirements, asset):
            dependencies = reviewed.dependencies(asset, allowed=requirements.operations)
            ready = all(
                d["status"] in ("available", "outside_step") for d in dependencies
            )
            options.append(
                ResourceOption(
                    key=asset["id"],
                    kind="skill",
                    name=asset["name"],
                    account="",
                    revision=asset["revision"],
                    available=asset["status"] == "active" and ready,
                    requirement_id=None,
                    dependencies=[
                        SkillDependency.model_validate(d) for d in dependencies
                    ],
                )
            )
        if asset["kind"] != "connection" or external_account(asset):
            continue
        for tool in asset["detail"]["tools"]:
            if not matches_tool(requirements, asset, tool):
                continue
            key = tool_key(asset["id"], tool["name"])
            policy = reviewed.policies.get(key)
            permitted = policy is not None
            if policy is not None:
                try:
                    declared_access(scope, policy)
                except CapabilityError:
                    permitted = False
            options.append(
                ResourceOption(
                    key=key,
                    kind="tool",
                    name=tool["name"],
                    account=asset["name"] + " · " + asset["detail"]["account_label"],
                    revision=asset["revision"],
                    available=permitted,
                    requirement_id=next(
                        req.requirement_id
                        for req in requirements.tools
                        if req.name == tool["name"]
                        and req.url == asset["detail"]["url"]
                    ),
                )
            )
            by_tool[key] = (asset, tool)
    return options, by_tool, reviewed


def _bindings(
    service: Capabilities,
    scope: dict[str, Any],
    assets: list[dict[str, Any]],
    choice: ResourceChoice,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    options, by_tool, reviewed = _available(service, scope, assets)
    issues = selection_issues(scope, choice.model_dump(), assets)
    if issues or not set(choice.tools + choice.skills) <= {
        o.key for o in options if o.available
    }:
        raise CapabilityError(
            "Choose exactly the available resources for this step", issues=issues
        )
    tools = {key: by_tool[key][0] for key in choice.tools}
    skills = [a for a in assets if a["id"] in choice.skills]
    if any(
        reviewed.missing_for_step(a, choice.tools, scope["requirements"].operations)
        for a in skills
    ):
        raise CapabilityError("Skill prerequisites are unavailable")
    policies = {key: reviewed.policies[key] for key in choice.tools}
    access = {key: declared_access(scope, policy) for key, policy in policies.items()}
    return {
        **choice.model_dump(mode="json"),
        "skill_mode": "explicit",
        "purpose": "",
        "access": access,
        "operations": {
            key: {
                "asset_id": tools[key]["id"],
                "entry": policy.operation,
                "effect": policy.effect,
                "verified_zero": policy.formal_execution_cost is not None,
            }
            for key, policy in policies.items()
        },
        "bindings": {a["id"]: a["revision"] for a in [*tools.values(), *skills]},
    }, tools


def _default(service, scope, assets, options):
    choice = ResourceChoice(
        tools=[o.key for o in options if o.available and o.kind == "tool"],
        skills=[o.key for o in options if o.available and o.kind == "skill"],
    )
    try:
        _bindings(service, scope, assets, choice)
    except CapabilityError:
        return None
    return choice


def resource_request_id(task, scope):
    return digest(
        {
            "task": str(task["id"]),
            "owner": str(task["owner_actor_id"]),
            "plan": task.get("accepted_plan_version"),
            "snapshot": task.get("pack_digest"),
            "requires": scope["requirements"].model_dump(mode="json"),
            "access": [
                r.model_dump(mode="json", exclude={"origin_steps"})
                for r in scope["access_requirements"]
            ],
        }
    )


async def path_status(service, owner, scope, entry, assets):
    if not entry:
        return "required"
    if entry["action"] == "refuse":
        return "refused"
    if entry["action"] == "withdraw":
        return "withdrawn"
    try:
        current, _ = _bindings(service, scope, assets, task_choice(entry))
    except CapabilityError:
        return "unavailable"
    if any(entry.get(k) != current[k] for k in ("bindings", "access")):
        return "unavailable"
    state = await permission_status(
        service.repo,
        owner,
        scope,
        entry,
        resource_delegations=service.resource_delegations,
    )
    if state == "revoked":
        return "withdrawn"
    if state == "expired":
        return "expired"
    if state == "active":
        return "active"
    return "unverified"


def _check_scope(options, requirements):
    tools = {o.requirement_id for o in options if o.available and o.kind == "tool"}
    skills = {o.name for o in options if o.available and o.kind == "skill"}
    return all(t.requirement_id in tools for t in requirements.tools) and all(
        s.name in skills for s in requirements.skills
    )


def managed_steps(
    task: dict[str, Any],
    workflow: Sequence[StepContract],
    attempt: dict[str, Any] | None,
) -> Iterator[tuple[int, StepContract, dict[str, Any]]]:
    """Resolve the same accepted step contexts for grants and impact reviews."""
    cursor = int(task["current_step"])
    for i, step in enumerate(workflow):
        need = step.managed_capabilities
        if not need or not (need.tools or need.skills):
            continue
        scope = step_scope(
            {**task, "current_step": i}, step, attempt if i == cursor else None
        )
        if not scope["special"]:
            yield i, step, scope


async def inspect_resources(
    service: Capabilities,
    owner: str,
    task: dict[str, Any],
    session: dict[str, Any],
    rows: list[dict[str, Any]],
    assets: list[dict[str, Any]],
) -> tuple[ResourcePage, dict[str, dict[str, Any]]]:
    repo = service.repo
    task_id = str(task["id"])
    now = datetime.now(UTC)
    cursor = int(task["current_step"])
    closed = bool(
        task["state"] in TASK_TERMINAL
        or task["cancel_requested_at"]
        or session["archived_at"]
        or str(session["active_task_id"]) != task_id
        or session["wheel"] == "user"
    )
    pack = await display_for_task(repo, task)
    attempt = (
        await repo.get_attempt(str(task["active_attempt_id"]))
        if task["active_attempt_id"]
        else None
    )
    calls = await repo.list_task_calls(owner, task_id)
    selected = active_bindings(rows)
    scopes = {}
    grouped = {}
    workflow = getattr(pack, "workflow", ())
    complete = [step.title for step in workflow[:cursor]]
    last = {}
    parents = {}
    policies = {}
    for row in rows:
        receipt = row["receipt"]
        for key in receipt["steps"]:
            last[key] = receipt
            invocation = (
                row["bindings"][key].get("authorization", {}).get("invocation_id")
            )
            if invocation:
                parents.setdefault(key, set()).add(invocation)
    for i, step, scope in managed_steps(task, workflow, attempt):
        need = scope["requirements"]
        context = scope["context"]
        scopes[context] = scope
        entry = selected.get(context)
        prior = last.get(context)
        options, by_tool, reviewed = _available(service, scope, assets)
        signature = resource_request_id(task, scope)
        if signature not in grouped:
            policies[signature] = {
                option.key: reviewed.policies[option.key].policy_digest
                for option in options
                if option.available and option.kind == "tool"
            }
            grouped[signature] = ResourceRequest(
                request_id=signature,
                revision=signature,
                requirements=list(scope["access_requirements"]),
                options=options,
                suggested=_default(service, scope, assets, options),
                skills={s.name: s.version for s in need.skills},
                paths=[],
                deadline=now + timedelta(hours=METHOD_SCOPE_HOURS),
                waiting=False,
                fixed=False,
            )
        group = grouped[signature]
        state = await path_status(service, owner, scope, entry, assets)
        historical = entry and entry.get("authorization")
        invocations = parents.get(context, set())
        usage = Counter(
            c["status"]
            for c in calls
            if c["parent_call_id"] in invocations and c["kind"] != "method"
        )
        uncertain = any(
            usage[x] for x in ("pending_dispatch", "dispatching", "unknown")
        )
        ready = bool(service.runtime_url and _check_scope(options, need))
        active = i == cursor
        settled = i < cursor
        actions = []
        if not closed and not settled:
            if state == "active":
                actions.append("withdraw")
            elif scope["editable"] and not uncertain:
                if state == "refused":
                    if ready:
                        actions.append("reconsider")
                else:
                    if ready:
                        actions.append("grant")
                    actions.append("refuse")
                    group.waiting = True
        group.paths.append(
            ResourcePath(
                context=context,
                step_id=step.step_id,
                title=step.title,
                index=i,
                delivery=[step.output_artifact],
                depends_on=list(step.input_refs),
                current=active,
                completed=settled,
                status="unavailable" if not ready and state == "required" else state,
                last_decision=prior["operation_id"] if prior else None,
                expires_at=historical.get("expires_at") if historical else None,
                selected=task_choice(entry) if historical else None,
                actions=actions,
                delegation_options=[
                    DelegationOption.model_validate(item)
                    for item in await service.delegation_options(owner, scope, by_tool)
                ],
                calls=dict(usage),
            )
        )
    from app.domain.workbench.formal_execution import is_formal

    if is_formal(task):
        from app.application.workbench.formal_resource_permissions import formal_grants

        async for item, formal in formal_grants(
            repo, owner, task, calls, last, now, closed
        ):
            grouped[item.request_id] = item
            scopes[item.paths[0].context] = formal
    for group in grouped.values():
        group.revision = digest(
            {
                "request": group.model_dump(
                    mode="json", exclude={"revision", "deadline"}
                ),
                "control": task["control_revision"],
                "operation_policies": policies.get(group.request_id),
                "budget": task["budget"],
                "wait": str(task.get("active_interaction_id"))
                if any(p.current for p in group.paths)
                else None,
                "paused": bool(task["paused_at"]),
            }
        )
    return ResourcePage(
        task_id=UUID(task_id),
        requests=list(grouped.values()),
        completed=complete,
        closed=closed,
        history=[ResourceReceipt.model_validate(r["receipt"]) for r in rows],
        paused=bool(task["paused_at"]),
        spent=str(task["budget"].get("used", "0")),
        currency=task["budget"].get("currency", "CNY"),
        checked_at=now,
    ), scopes


async def resource_page(service, owner, task_id):
    repo = service.repo
    task = await repo.get_task(task_id, owner_actor_id=owner)
    session = await repo.get_session(str(task["session_id"]), owner_actor_id=owner)
    rows = await repo.resource_decisions(owner, task_id)
    page, _ = await inspect_resources(
        service, owner, task, session, rows, await repo.capability_assets(owner)
    )
    return page


async def resource_receipt(service, owner, task_id, operation_id):
    from app.domain.workbench.errors import NotFound

    await service.repo.get_task(task_id, owner_actor_id=owner)
    rows = await service.repo.resource_decisions(
        owner, task_id, operation_id=operation_id
    )
    if not rows:
        raise NotFound("Resource decision not found")
    return ResourceReceipt.model_validate(rows[0]["receipt"])


async def decide_resource(service, owner, task_id, body: ResourceDecision):
    repo = service.repo
    fingerprint = digest(body.model_dump(mode="json"))
    async with repo.transaction():
        task = await repo.get_task(task_id, owner_actor_id=owner, for_update=True)
        rows = await repo.resource_decisions(owner, task_id)
        for row in rows:
            if row["receipt"]["operation_id"] == str(body.operation_id):
                if row["request_digest"] != fingerprint:
                    raise IdempotencyConflict(
                        "Decision number already used with different terms"
                    )
                return ResourceReceipt.model_validate(row["receipt"])
        sid = str(task["session_id"])
        session = await repo.get_session(sid, owner_actor_id=owner, for_update=True)
        selected = await repo.capability_selection(owner, sid, lock=True)
        assets = await repo.capability_assets(owner, lock=True)
        page, scopes = await inspect_resources(
            service, owner, task, session, rows, assets
        )
        group = next(
            (g for g in page.requests if g.request_id == body.request_id), None
        )
        if not group or group.revision != body.revision:
            raise StaleStateVersion("The requested steps or authorities have changed")
        paths = {path.context: path for path in group.paths}
        if not set(body.contexts) <= paths.keys() or any(
            body.action not in paths[k].actions for k in body.contexts
        ):
            raise CapabilityError("Decision is not available on this step")
        if body.previous and any(
            paths[k].last_decision != body.previous for k in body.contexts
        ):
            raise StaleStateVersion("The original refusal changed")
        bindings = {}
        current = active_bindings(rows)
        now = datetime.now(UTC)
        expiry = None
        for k in body.contexts:
            scope = scopes[k]
            if body.action == "withdraw" and "formal" in scope:
                from app.application.workbench.formal_resource_permissions import (
                    withdraw_formal,
                )

                await withdraw_formal(repo, owner, task, scope, k)
                entry = {}
            elif body.action == "withdraw" and "execution" in scope:
                entry = {}
            elif body.action == "withdraw":
                await service.withdraw_path(
                    owner,
                    sid,
                    scope,
                    selected,
                    current,
                    reason="owner_permission_revoked",
                )
                entry = current[k]
            elif body.action in ("grant", "reconsider") and "execution" in scope:
                from app.application.workbench.execution_permissions import (
                    renew_permission,
                )

                entry, expiry = renew_permission(body, scope, group, now)
            elif body.action == "refuse":
                entry = {}
            else:
                choice = body.choice or group.suggested
                if not choice:
                    raise CapabilityError(
                        "Select an account for every required resource"
                    )
                entry, by_tool = _bindings(service, scope, assets, choice)
                ceilings = [
                    d.expires_at
                    for d in paths[k].delegation_options
                    if choice.delegations.get(d.tool_key) == d.authority
                ]
                deadline = body.expires_at or min([group.deadline, *ceilings])
                if deadline > group.deadline:
                    raise CapabilityError("Cannot extend beyond this task permission")
                entry["authorization"] = await confirm_method_permissions(
                    repo,
                    owner,
                    scope,
                    entry["access"],
                    by_tool,
                    expires_at=deadline,
                    delegations=choice.delegations,
                    resource_delegations=service.resource_delegations,
                )
                expiry = min(expiry, deadline) if expiry else deadline
            if body.action in ("grant", "reconsider"):
                entry["decision_id"] = str(body.operation_id)
                entry["resources"] = {
                    asset["id"]: {
                        "name": asset["name"],
                        "account": asset["detail"].get("account_label"),
                        "version": str(
                            asset["detail"].get("version", asset["revision"])
                        ),
                    }
                    for asset in assets
                    if asset["id"] in entry["bindings"]
                }
            bindings[k] = {**entry, "action": body.action}
        affected = {k: paths[k].title for k in body.contexts}
        granted = body.action in ("grant", "reconsider")
        outstanding = [
            p.context
            for g in page.requests
            for p in g.paths
            if not p.completed
            and (not granted if p.context in affected else p.status != "active")
        ]
        from app.application.workbench.resource_waits import settle_wait

        resumed = await settle_wait(repo, owner, task, session, body, paths)
        receipt = ResourceReceipt(
            task_id=UUID(task_id),
            request_id=body.request_id,
            operation_id=body.operation_id,
            revision=len(rows) + 1,
            previous=body.previous,
            action=body.action,
            decided_at=now,
            expires_at=expiry,
            steps=affected,
            deadlines={
                k: v["authorization"]["expires_at"]
                for k, v in bindings.items()
                if granted
            },
            authorized={
                k: v["authorization"]["grants"] for k, v in bindings.items() if granted
            },
            outstanding=outstanding,
            resumed=resumed,
            paused=page.paused,
        )
        await repo.record_resource_decision(
            owner,
            task_id,
            request_digest=fingerprint,
            receipt=receipt.model_dump(mode="json"),
            bindings=bindings,
        )
        await repo.append_event(
            session_id=sid,
            task_id=task_id,
            kind="task",
            event_type="method/resourceDecided",
            payload={
                "operation_id": str(body.operation_id),
                "request_id": body.request_id,
                "revision": receipt.revision,
                "action": body.action,
                "steps": list(affected),
                "outstanding": outstanding,
            },
        )
        return receipt
