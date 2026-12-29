"""Project original owner decisions and recheck each path without dispatching or repairing."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid5

from app.application.workbench.read_approvals import _revision
from app.application.workbench.resource_permissions import inspect_resources
from app.domain.workbench.capabilities import CapabilityError, digest, external_account
from app.domain.workbench.errors import (
    Forbidden,
    NotFound,
    StaleStateVersion,
    WorkbenchError,
)
from app.domain.workbench.method_capabilities import program_entry_key
from app.domain.workbench.resource_grants import (
    Grant,
    GrantFilters,
    GrantGap,
    GrantPath,
    Grants,
)
from app.domain.workbench.skill_dependencies import SkillOperations
from app.domain.workbench.skill_execution import script_tool
from app.domain.workbench.states import TASK_TERMINAL
from app.domain.workbench.tool_operations import reviewed_zero_cost

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


def _installation(
    svc: Capabilities, asset: dict[str, Any], reviewed: SkillOperations
) -> Grant:
    data = asset["detail"]
    status = asset["status"]
    common: dict = dict(
        name=asset["name"],
        asset_id=asset["id"],
        version=str(data.get("version", asset["revision"])),
        account=data.get("account_label"),
    )
    paths = []
    if asset["kind"] == "connection":
        # An unusable operation must not mask the account action required to repair it.
        unavailable = "unavailable" if status == "active" else status
        for tool in data.get("tools", []):
            try:
                op = svc.library.operation(asset, tool)
            except CapabilityError:
                paths.append(GrantPath(**common, state=unavailable, entry=tool["name"]))
                continue
            paths.append(
                GrantPath(
                    **common,
                    entry=tool["name"],
                    state=status,
                    effect=op.effect,
                    verified_zero=op.formal_execution_cost is not None,
                )
            )
        if not paths:
            paths.append(GrantPath(**common, state=unavailable))
    elif asset["kind"] == "skill":
        deps = reviewed.dependencies(asset)
        missing = [d["tool_name"] for d in deps if d["status"] != "available"]
        state = (
            "disabled" if status != "active" else "dependency" if missing else "active"
        )
        paths.append(
            GrantPath(
                **common,
                entry="SKILL.md",
                effect="instruction",
                state=state,
                dependencies=missing,
            )
        )
        if tool := script_tool(asset):
            paths.append(
                GrantPath(
                    **common,
                    entry=tool["name"],
                    effect="script",
                    state=state,
                    dependencies=missing,
                )
            )
    return Grant(
        grant_id=asset["id"],
        basis="installation",
        revision=str(asset["revision"]),
        decided_at=asset["updated_at"],
        paths=paths,
    )


async def _qualifications(
    svc: Capabilities,
    owner: str,
    subject: str,
    now: datetime,
    assets: list[dict[str, Any]],
) -> AsyncIterator[Grant]:
    reviewed = SkillOperations(svc.operations, assets)
    for asset in assets:
        if not external_account(asset) and asset["kind"] in ("connection", "skill"):
            yield _installation(svc, asset, reviewed)
    for row in await svc.repo.grant_registrations(owner):
        key = row["source_id"]
        v = str(row["version"])
        entries = [row["name"]]
        if row["kind"] == "script":
            primary = row["program_entry"]
            more = row["alternatives"] or ()
            entries = (
                [
                    program_entry_key(launch, multiple=bool(more))
                    for launch in (primary, *more)
                ]
                if primary
                else [None]
            )
        path = GrantPath(
            name=row["name"],
            asset_id=key,
            version=v,
            effect=row["kind"],
            state="withdrawn"
            if row["withdrawn_at"]
            else "disabled"
            if row["disabled_at"]
            else "active"
            if row["kind"] == "script" and row["program_entry"]
            else "unavailable",
            changed_at=row["withdrawn_at"] or row["control_changed_at"],
        )
        yield Grant(
            grant_id=uuid5(UUID(owner), f"source/{key}/{v}"),
            basis="registration",
            reference=str(key),
            revision=v,
            decided_at=row["registered_at"],
            paths=[path.model_copy(update={"entry": entry}) for entry in entries],
        )
    licenses = svc.formal_sources.source_licenses
    issued = licenses.issued_to(subject)
    if not issued:
        return
    from app.application.workbench.platform_programs import published

    editions = await published(svc.formal_sources, subject)
    pins = [r.source for r in issued if r.source.kind == "service_function"]
    available = (
        {
            ("service_function", x.provider, str(x.version), x.digest, x.name)
            for x in await svc.repo.incubation_function_revisions(pins)
        }
        if pins
        else set()
    )
    for r in issued:
        src = r.source
        if src.kind == "a2a":
            continue
        state = "active"
        if r.status == "revoked":
            state = "withdrawn"
        elif r.expires_at <= now:
            state = "expired"
        elif r.valid_from > now or (not r.program and not r.rights.execute):
            state = "unavailable"
        paths = []
        if r.program:
            if not r.program.view:
                continue
            source_id = UUID(src.source)
            edition = editions.get((source_id, int(src.version)))
            if not edition and state == "active":
                state = "unavailable"
            paths.append(
                GrantPath(
                    name=edition.source.name if edition else src.entry,
                    asset_id=source_id,
                    entry=src.entry,
                    version=src.version,
                    effect="script",
                    state=state,
                )
            )
        elif src.kind == "service_function":
            state = (
                state if src.key() in available or state != "active" else "unavailable"
            )
            paths.append(
                GrantPath(
                    name=src.entry,
                    entry=src.entry,
                    state=state,
                    version=src.version,
                    effect="function",
                )
            )
        else:
            for asset in assets:
                if external_account(asset):
                    continue
                if any(
                    v.license_basis == r.basis
                    for v in svc.formal_sources._sources(asset, subject, now=now)
                ):
                    paths.append(
                        GrantPath(
                            name=asset["name"],
                            account=asset["detail"].get("account_label"),
                            asset_id=asset["id"],
                            entry=src.entry,
                            state=state,
                            version=src.version,
                        )
                    )
        if not paths:
            paths.append(
                GrantPath(
                    name=src.entry,
                    entry=src.entry,
                    version=src.version,
                    state="unavailable" if state == "active" else state,
                )
            )
        yield Grant(
            grant_id=uuid5(UUID(owner), "license/" + r.record_id),
            basis="platform",
            reference=r.record_id,
            decided_at=r.valid_from,
            expires_at=r.expires_at,
            revision=str(r.revision),
            paths=paths,
        )


def _decision_paths(context, entry, receipt, live, closed, changes, assets):
    expires = receipt.deadlines[context]
    state = "unverified"
    change = next(
        (r for r in changes if r.revision > receipt.revision and context in r.steps),
        None,
    )
    if change:
        state = "withdrawn" if change.action == "withdraw" else "replaced"
    elif live:
        state = live.status
        if state == "active" and (closed or live.completed):
            state = "ended"
    for key in entry["bindings"]:
        original = entry["resources"][key]
        asset = assets.get(key)
        path = GrantPath(
            name=original["name"],
            account=original["account"],
            version=original["version"],
            state=state if asset or state != "active" else "unavailable",
            asset_id=key if asset else None,
            expires_at=expires,
            context=context,
            step=receipt.steps[context],
            changed_at=change.decided_at if change else None,
        )
        if key in entry["skills"]:
            yield path.model_copy(update={"entry": "SKILL.md", "effect": "instruction"})
        for tool, access in entry["access"].items():
            operation = entry["operations"][tool]
            if operation["asset_id"] != key:
                continue
            req = access["requirement"]
            transfer = req["data_transfer"]
            yield path.model_copy(
                update={
                    "entry": operation["entry"],
                    "effect": operation["effect"],
                    "verified_zero": operation["verified_zero"],
                    "purpose": transfer["purpose"],
                    "destination": transfer["destination"],
                    "fields": transfer["argument_fields"],
                    "delegated": tool in entry["delegations"],
                }
            )


async def _task(
    svc: Capabilities,
    owner: str,
    task_id: UUID,
    assets: list[dict[str, Any]],
    items: list[Grant],
    gaps: list[GrantGap],
) -> None:
    repo = svc.repo
    task = await repo.get_task(str(task_id), owner_actor_id=owner)
    sid = str(task["session_id"])
    session = await repo.get_session(sid, owner_actor_id=owner)
    rows = await repo.resource_decisions(owner, str(task_id))
    page, scopes = await inspect_resources(svc, owner, task, session, rows, assets)
    index = {a["id"]: a for a in assets}
    live = {p.context: p for g in page.requests for p in g.paths}
    for row, receipt in zip(rows, page.history, strict=True):
        if receipt.action not in ("grant", "reconsider"):
            continue
        paths = [
            p
            for ctx, entry in sorted(
                row["bindings"].items(),
                key=lambda pair: live[pair[0]].index if pair[0] in live else len(live),
            )
            for p in _decision_paths(
                ctx, entry, receipt, live.get(ctx), page.closed, page.history, index
            )
        ]
        if paths:
            items.append(
                Grant(
                    basis="decision",
                    grant_id=receipt.operation_id,
                    revision=str(receipt.revision),
                    task_id=task_id,
                    session_id=UUID(sid),
                    decided_at=receipt.decided_at,
                    expires_at=receipt.expires_at,
                    paths=paths,
                )
            )
    for ctx, path in live.items():
        if not page.closed and not path.completed and path.status != "active":
            gaps.append(
                GrantGap(
                    name=path.title, state=path.status, task_id=task_id, context=ctx
                )
            )
        scope = scopes[ctx]
        if "execution" in scope:
            grant_id, revision = scope["execution"], scope["revision"]
            requirements = scope["requirements"] or [None]
        elif "formal" in scope:
            original = scope["original"]
            grant_id, revision = original.call_id, original.revision
            requirements = [original.grants[0].requirement]
        else:
            continue
        asset = index.get(str(scope["asset_id"]))
        state = (
            "ended"
            if path.status == "active" and (page.closed or path.completed)
            else path.status
        )
        original_grant = Grant(
            basis="formal",
            grant_id=grant_id,
            revision=str(revision),
            task_id=task_id,
            session_id=UUID(sid),
            decided_at=scope["issued_at"],
            expires_at=path.expires_at,
            paths=[
                GrantPath(
                    name=asset["name"]
                    if asset
                    else req.capability_ref
                    if req
                    else path.title,
                    account=asset["detail"].get("account_label") if asset else None,
                    asset_id=asset["id"] if asset else None,
                    version=req.version if req else scope["version"],
                    entry=", ".join(req.operations) if req else scope["entry"],
                    purpose=req.data_transfer.purpose if req else path.title,
                    destination=req.data_transfer.destination if req else None,
                    fields=list(req.data_transfer.argument_fields) if req else [],
                    state=state,
                    effect=scope["effect"],
                    step=path.title,
                    context=ctx,
                    expires_at=path.expires_at,
                )
                for req in requirements
            ],
        )
        if "execution" in scope:
            items.extend(_execution_history(original_grant, scope, ctx, page.history))
        else:
            items.append(original_grant)


def _execution_history(original, scope, ctx, history):
    """Keep initial consent and each renewal distinct, even after the path ends."""
    grant = original
    deadline = scope["original_deadline"]
    for receipt in history:
        if ctx not in receipt.steps:
            continue
        if grant:
            state = (
                "expired"
                if deadline <= receipt.decided_at
                else "withdrawn"
                if receipt.action == "withdraw"
                else "replaced"
            )
            yield grant.model_copy(
                update={
                    "expires_at": deadline,
                    "paths": [
                        p.model_copy(
                            update={
                                "state": state,
                                "expires_at": deadline,
                                "changed_at": receipt.decided_at,
                            }
                        )
                        for p in grant.paths
                    ],
                }
            )
            grant = None
        if receipt.action in ("grant", "reconsider"):
            deadline = receipt.deadlines[ctx]
            grant = original.model_copy(
                update={
                    "basis": "decision",
                    "grant_id": receipt.operation_id,
                    "revision": str(receipt.revision),
                    "decided_at": receipt.decided_at,
                }
            )
    if grant:
        yield grant


def _session_grant(
    row: Mapping[str, Any], index: dict[str, dict[str, Any]], now: datetime
) -> Grant:
    from app.domain.workbench.method_authorization import MethodAuthorization

    original = MethodAuthorization.model_validate(row["original"])
    [permission] = original.grants
    req = permission.requirement
    asset = index.get(str(row["source_asset_id"]))
    state = "unverified"
    if row["current"] and permission.recipient_call_id == original.call_id:
        current = MethodAuthorization.model_validate(row["current"])
        if current.revoked:
            state = "withdrawn"
        elif row["status"] in ("succeeded", "failed", "not_dispatched", "cancelled"):
            state = "ended"
        elif permission.expires_at <= now:
            state = "expired"
        elif current == original and row["status"] == "pending_dispatch":
            if (
                asset
                and asset["status"] == "active"
                and permission.connection_revision == asset["revision"]
                and permission.connection_id == row["source_asset_id"]
            ):
                state = "active"
            else:
                state = "unavailable"
    return Grant(
        grant_id=original.call_id,
        basis="formal",
        revision=str(original.revision),
        session_id=row["session_id"],
        decided_at=row["created_at"],
        expires_at=permission.expires_at,
        paths=[
            GrantPath(
                state=state,
                name=row["name"] if asset else req.capability_ref,
                asset_id=asset["id"] if asset else None,
                account=row["account"] if asset else None,
                version=req.version,
                purpose=req.data_transfer.purpose,
                destination=req.data_transfer.destination,
                fields=list(req.data_transfer.argument_fields),
                entry=", ".join(req.operations),
                effect=row["effect"],
                verified_zero=reviewed_zero_cost(row["cost_terms"]),
            )
        ],
    )


def _read(
    svc: Capabilities,
    row: Mapping[str, Any],
    asset: dict[str, Any] | None,
    decisions: set[tuple[str, str | None]],
    now: datetime,
) -> Grant:
    op = row["op"]
    state = "unverified"
    if row["read_revoked_at"]:
        state = "withdrawn"
    elif row["read_scope_until"] <= now:
        state = "expired"
    elif row["task_state"] in TASK_TERMINAL or row["archived_at"]:
        state = "ended"
    elif (
        not asset
        or asset["status"] != "active"
        or str(asset["revision"]) != row["version"]
    ):
        state = "unavailable"
    elif row["selected"] != str(row["current_selection"]):
        state = "replaced"
    elif row["decision"] and (row["decision"], row["context"]) not in decisions:
        state = "unavailable"
    elif row["status"] == "succeeded":
        tool = next(
            (t for t in asset["detail"]["tools"] if t["name"] == row["entry"]), None
        )
        try:
            state = (
                "active"
                if tool
                and svc.library.operation(asset, tool).policy_digest
                == op["policy_digest"]
                else "unavailable"
            )
        except CapabilityError:
            state = "unavailable"
    return Grant(
        grant_id=row["id"],
        basis="read",
        revision=_revision(row),
        task_id=row["task_id"],
        session_id=row["session_id"],
        decided_at=row["approved_at"],
        expires_at=row["read_scope_until"],
        paths=[
            GrantPath(
                name=row["name"] or op["operation"],
                asset_id=asset["id"] if asset else None,
                account=row["account"],
                state=state,
                entry=op["operation"],
                version=row["version"],
                purpose=row["purpose"],
                effect="read",
                destination=op["data_transfer"]["destination"],
                changed_at=row["read_revoked_at"],
                verified_zero=reviewed_zero_cost(op.get("formal_execution_cost")),
            )
        ],
    )


def _matching_grant(item: Grant, filters: GrantFilters) -> Grant | None:
    if (
        filters.task_id
        and item.task_id != filters.task_id
        or filters.grant_id
        and item.grant_id != filters.grant_id
        or filters.basis
        and item.basis != filters.basis
    ):
        return None
    term = filters.term.strip().casefold()
    dated = filters.since or filters.until
    if not (filters.asset_id or filters.version or term or dated):
        return item
    # Keep one decision, but scope its paths before deriving state, counts and pagination.
    paths = []
    for path in item.paths:
        if (
            filters.asset_id
            and path.asset_id != filters.asset_id
            or filters.version
            and path.version != filters.version
        ):
            continue
        if dated and not any(
            stamp
            and (not filters.since or stamp >= filters.since)
            and (not filters.until or stamp < filters.until)
            for stamp in (item.decided_at, path.changed_at)
        ):
            continue
        if (
            term
            and term
            not in " ".join(
                str(x)
                for x in (
                    item.grant_id,
                    item.reference,
                    item.task_id,
                    path.name,
                    path.entry,
                    path.purpose,
                    path.account,
                    path.step,
                    path.version,
                    path.asset_id,
                )
                if x
            ).casefold()
        ):
            continue
        paths.append(path)
    if not paths:
        return None
    expiry = min((p.expires_at for p in paths if p.expires_at), default=item.expires_at)
    return item.model_copy(update={"paths": paths, "expires_at": expiry})


def _visible(item, view):
    states = {p.state for p in item.paths}
    if view == "active":
        return "active" in states
    if view == "inactive":
        return bool(states - {"active", "unverified"})
    if view == "unverified":
        return "unverified" in states
    if view == "resources":
        return item.basis in ("installation", "registration", "platform")
    if view == "tasks":
        return item.basis in ("decision", "formal", "read")
    return True


def _page(
    owner: str,
    items: list[Grant],
    filters: GrantFilters,
    gaps: list[GrantGap],
    now: datetime,
) -> Grants:
    matches = [grant for item in items if (grant := _matching_grant(item, filters))]
    unverified = sum(_visible(x, "unverified") for x in matches)
    rows = [x for x in matches if _visible(x, filters.view)]
    rows.sort(
        key=lambda g: (
            g.expires_at or datetime.max.replace(tzinfo=UTC),
            g.grant_id,
            g.basis,
        )
    )
    # Reread all entitlements on each page. A concurrent grant, withdrawal or expiry
    # invalidates the continuation instead of silently skipping an independent basis.
    generation = digest(
        [
            str(owner),
            filters.model_dump(mode="json", exclude={"cursor"}),
            [
                [
                    str(g.grant_id),
                    g.basis,
                    g.revision,
                    [
                        [str(p.asset_id), p.context, p.entry, p.version, p.state]
                        for p in g.paths
                    ],
                ]
                for g in rows
            ],
        ]
    )
    start = 0
    if filters.cursor:
        for i, g in enumerate(rows):
            if filters.cursor == digest([generation, str(g.grant_id), g.basis]):
                start = i + 1
                break
        else:
            raise StaleStateVersion(
                "Reload authorizations after changing accounts, sources or filters"
            )
    end = start + filters.limit
    cursor = None
    if end < len(rows):
        last = rows[end - 1]
        cursor = digest([generation, str(last.grant_id), last.basis])
    if (
        filters.grant_id
        or filters.basis
        or filters.asset_id
        or filters.version
        or filters.since
        or filters.until
        or filters.term
    ):
        gaps = [
            g
            for g in gaps
            if any(
                (
                    g.task_id
                    and g.task_id == r.task_id
                    and (not g.context or any(p.context == g.context for p in r.paths))
                )
                or (g.asset_id and any(p.asset_id == g.asset_id for p in r.paths))
                for r in matches
            )
        ]
    return Grants(
        items=rows[start:end],
        matched=len(rows),
        unverified=unverified,
        gaps=gaps,
        cursor=cursor,
        checked_at=now,
    )


async def search(
    svc: Capabilities, owner: str, subject: str, filters: GrantFilters
) -> Grants:
    now = await svc.repo.history_clock()
    assets = await svc.repo.capability_assets(owner)
    index = {a["id"]: a for a in assets}
    items = []
    gaps = []
    if not filters.task_id and filters.basis not in ("read", "decision", "formal"):
        items = [g async for g in _qualifications(svc, owner, subject, now, assets)]
        for g in items:
            if (
                g.basis == "installation"
                and not any(p.state == "active" for p in g.paths)
                and g.paths[0].state
                in (
                    "dependency",
                    "disabled",
                    "reauth_required",
                    "disconnected",
                    "unavailable",
                )
            ):
                gaps.append(
                    GrantGap(
                        name=g.paths[0].name,
                        account=g.paths[0].account,
                        state=g.paths[0].state,
                        asset_id=g.grant_id,
                    )
                )
    if filters.basis not in ("installation", "registration", "platform"):
        if not filters.task_id and filters.basis in (None, "formal"):
            for row in await svc.repo.session_method_grants(owner):
                items.append(_session_grant(row, index, now))
        for task_id in await svc.repo.grant_tasks(owner, filters.task_id):
            try:
                await _task(svc, owner, task_id, assets, items, gaps)
            except (NotFound, Forbidden):
                continue
            except (WorkbenchError, ValueError):
                gaps.append(
                    GrantGap(name=str(task_id), task_id=task_id, state="unverified")
                )
        decisions = {
            (str(g.grant_id), p.context)
            for g in items
            if g.basis == "decision"
            for p in g.paths
            if p.state == "active"
        }
        for row in await svc.repo.grant_reads(owner, filters.task_id):
            items.append(
                _read(svc, row, index.get(str(row["source_asset_id"])), decisions, now)
            )
    return _page(owner, items, filters, gaps, now)
