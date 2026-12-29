"""Session selection and method resource requirements."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.application.workbench import (
    runtime_preparation,
)
from app.application.workbench.method_access import declared_access
from app.application.workbench.method_authorizations import (
    permission_status as method_permission_status,
)
from app.application.workbench.method_capabilities import (
    method_scope,
    selection_issues,
)
from app.application.workbench.operation_labels import account_labels
from app.application.workbench.resource_permissions import (
    active_bindings,
)
from app.application.workbench.skill_programs import programs_for
from app.application.workbench.tool_registry import (
    operation_accounts,
)
from app.application.workbench.turn_operations import turn_operations
from app.domain.workbench.capabilities import (
    SESSION_TOOL_LIMIT,
    CapabilityError,
    SelectionPut,
    skill_snapshot,
    tool_key,
)
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.mcp_refresh import selection_current
from app.domain.workbench.method_capabilities import (
    AccessRequirement,
    matches_skill,
    matches_tool,
)
from app.domain.workbench.operation_defaults import (
    operation_pin,
    selection_proof,
)
from app.domain.workbench.platform_tools import DATA_PLANNING_TOOLS
from app.domain.workbench.skill_dependencies import SkillOperations

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


class ConversationChoices:
    def __init__(self, services: Capabilities) -> None:
        self.services = services
        self.repo = services.repo

    async def selection(self, owner: str, session_id: str) -> dict[str, Any]:
        async with self.repo.transaction():
            await self.services.scope.lock_turn(owner, session_id)
            selected = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            if not selected["detail"]:
                # Pre-existing conversations did not consent to defaults added later.
                selected = await self.repo.capability_save_selection(
                    owner,
                    session_id,
                    selected["revision"],
                    {"tools": [], "skills": [], "purpose": "", "bindings": {}},
                )
        return await self.view(owner, session_id, selected)

    async def eligible_formal_refs(
        self, owner: str, references: list[dict[str, Any]]
    ) -> set[MethodRef]:
        if not references:
            return set()
        subject = await self.repo.subject_of_actor(owner)
        if not subject or self.services.formal_market is None:
            raise CapabilityError("Formal method market qualification is unavailable")
        return await self.services.formal_market.eligible_formal_refs(
            subject, references
        )

    async def require_formal_use(self, owner: str, reference: dict[str, Any]) -> None:
        if not await self.eligible_formal_refs(owner, [reference]):
            raise Forbidden("This method version is not listed for the owner")

    async def view(
        self,
        owner: str,
        session_id: str,
        selected: dict[str, Any],
        *,
        eligible: set[MethodRef] | None = None,
    ) -> dict[str, Any]:
        session = await self.repo.get_session(session_id, owner_actor_id=owner)
        assets = await self.repo.capability_assets(owner)
        detail = selected["detail"]
        scope = await method_scope(self.repo, owner, session)
        if scope:
            paths = active_bindings(
                await self.repo.resource_decisions(owner, str(scope["task"]["id"]))
            )
            detail = paths.get(scope["context"], {})
        issues = (
            selection_issues(scope, detail, assets)
            if scope
            else list(detail.get("default_issues", []))
        )
        editable = (
            not scope and session["wheel"] == "user" and not session.get("archived_at")
        )
        ordinary = (
            editable
            and session.get("kind") in ("chat", "work")
            and not session.get("active_task_id")
        )
        formal_methods = detail.get("formal_methods", []) if ordinary else []
        if formal_methods:
            from app.application.workbench.formal_session_tools import (
                FormalSessionTools,
            )

            issues.extend(
                await FormalSessionTools(self.services).issues(
                    owner, formal_methods, eligible=eligible
                )
            )
        from app.application.workbench.conversation_programs import review_selection

        picks = (
            await review_selection(self.repo, owner, detail.get("programs", ()))
            if ordinary
            else []
        )
        issues.extend(
            {"ref": str(item.pin.source_id), "code": "program_changed"}
            for item in picks
            if item.status != "active"
        )
        reviewed = SkillOperations(self.services.operations, assets)
        by_tool = reviewed.by_tool
        by_id = {a["id"]: a for a in assets}
        labels = await account_labels(self.repo, owner, assets)
        for key, (asset, tool) in by_tool.items():
            policy = reviewed.policies.get(key)
            if policy is None:
                continue
            try:
                if scope and matches_tool(scope["requirements"], asset, tool):
                    grant = declared_access(scope, policy)
                    if (
                        key in detail.get("tools", [])
                        and detail.get("access", {}).get(key) != grant
                    ):
                        issues.append(
                            {"ref": key, "code": "method_permission_unconfirmed"}
                        )
            except CapabilityError:
                reviewed.policies.pop(key)
        bound_tools = set()
        bindings = detail.get("bindings", {})
        snapshot = detail.get("skill_snapshot")
        trusted = scope is not None or isinstance(snapshot, dict)
        skill_mode = detail.get("skill_mode", "explicit") if trusted else "explicit"
        skill_ids = detail.get("skills", []) if trusted else []
        if not trusted and (detail.get("skill_mode") == "auto" or detail.get("skills")):
            issues.append({"ref": "skills", "code": "scope_unverified"})
        for key in detail.get("tools", []):
            pair = by_tool.get(key)
            if not pair or pair[0]["status"] != "active":
                issues.append({"ref": key, "code": "connection_unavailable"})
            elif not selection_current(
                pair[0],
                pair[1]["name"],
                bindings.get(pair[0]["id"]),
                personal=not scope,
            ):
                issues.append({"ref": key, "code": "revision_changed"})
            elif key not in reviewed.policies:
                issues.append({"ref": key, "code": "operation_unavailable"})
            elif not scope and detail.get("operation_pins", {}).get(
                key
            ) != operation_pin(pair[0], reviewed.policies[key]):
                issues.append({"ref": key, "code": "operation_changed"})
            else:
                bound_tools.add(key)
        for key in skill_ids:
            asset = by_id.get(key)
            if not asset or asset["kind"] != "skill" or asset["status"] != "active":
                issues.append({"ref": key, "code": "skill_unavailable"})
            elif bindings.get(key) != asset["revision"] or (
                not scope and (snapshot or {}).get(key) != skill_snapshot(asset)
            ):
                issues.append({"ref": key, "code": "revision_changed"})
            elif scope and reviewed.missing_for_step(
                asset, bound_tools, scope["requirements"].operations
            ):
                issues.append({"ref": key, "code": "missing_dependencies"})
        if (
            detail.get("tools") or skill_ids or formal_methods or picks
        ) and not self.services.runtime_url:
            issues.append({"ref": "runtime", "code": "runtime_unconfigured"})
        runtime = selected["runtime"]
        method = None
        if scope:
            task, step, attempt = scope["task"], scope["step"], scope["attempt"]
            attempt_step = attempt["step_id"] if attempt else None
            special = scope["special"]
            permission_status = await method_permission_status(
                self.repo,
                owner,
                scope,
                detail,
                resource_delegations=self.services.resource_delegations,
            )
            if scope["requirements"].tools or scope["requirements"].skills:
                if permission_status != "active" and (
                    detail.get("tools") or detail.get("skills")
                ):
                    issues.append(
                        {
                            "ref": "method",
                            "code": "method_permission_" + permission_status,
                        }
                    )
            method = {
                "task_id": str(task["id"]),
                "profile_id": task["profile_id"],
                "step_id": attempt["step_id"]
                if attempt and special
                else (step.step_id if step else None),
                "declared_tools": sorted(DATA_PLANNING_TOOLS)
                if special and attempt_step == "data-plan"
                else ([] if special or not step else list(step.tools)),
                "managed_bindings_supported": True,
                "context": scope["context"],
                "requirements": scope["requirements"].model_dump(mode="json"),
                "access_requirements": [
                    r.model_dump(mode="json") for r in scope["access_requirements"]
                ],
                "permission_status": permission_status,
                "delegation_options": await self.delegation_options(
                    owner, scope, by_tool
                ),
            }
        skills = [
            a
            for a in assets
            if a["kind"] == "skill"
            and (not scope or matches_skill(scope["requirements"], a))
        ]
        programs = await programs_for(self.repo, owner, skills)
        return {
            "session_id": session_id,
            "method": method,
            "revision": selected["revision"],
            "tools": detail.get("tools", []),
            "skills": skill_ids,
            "skill_revisions": {
                key: bindings[key] for key in skill_ids if key in bindings
            },
            "formal_methods": formal_methods,
            "programs": [item.model_dump(mode="json") for item in picks],
            "delegations": detail.get("delegations", {}) if scope else {},
            "skill_mode": "explicit" if method else skill_mode,
            "purpose": detail.get("purpose", ""),
            "issues": issues,
            "editable": editable,
            "prepared_revision": runtime.get("selection_revision"),
            "turn": await turn_operations(
                self.repo, owner, session, selected, reviewed
            ),
            "preparation": "method_managed"
            if scope
            and (runtime.get("method") or {}).get("context") != scope["context"]
            else runtime.get("status", "not_prepared"),
            "tool_limit": SESSION_TOOL_LIMIT,
            "script_skills": [
                asset["id"]
                for asset in skills
                if ordinary
                and asset["id"] in skill_ids
                and asset["status"] == "active"
                and runtime_preparation.offers_script(self.services, asset)
            ],
            "operation_accounts": operation_accounts(
                self.services.operations,
                assets,
                reviewed.policies,
                labels,
                scope["requirements"] if scope else None,
            ),
            "available_skills": [
                reviewed.public_asset(
                    a,
                    programs=programs,
                    selected_tools=bound_tools,
                    allowed=scope["requirements"].operations if scope else None,
                )
                for a in skills
            ],
        }

    async def delegation_options(
        self, owner: str, scope: dict[str, Any], by_tool: dict[str, Any]
    ) -> list[dict[str, Any]]:
        from app.application.workbench.method_authorizations import delegation_binding

        try:
            binding = await delegation_binding(self.repo, scope)
        except (CapabilityError, ValueError):
            # Unsupported legacy identity never becomes a delegable option.
            # Rendering it must retain its existing direct-only behavior.
            return []
        if binding is None:
            return []
        options = []
        for key, (asset, tool) in by_tool.items():
            if asset["status"] != "active" or not matches_tool(
                scope["requirements"], asset, tool
            ):
                continue
            try:
                access = declared_access(
                    scope, self.services.library.operation(asset, tool)
                )
                records = self.services.resource_delegations.options(
                    owner,
                    binding=binding,
                    connection_id=asset["id"],
                    connection_revision=asset["revision"],
                    operation_digest=access["operation_digest"],
                    requirement=AccessRequirement.model_validate(access["requirement"]),
                    now=datetime.now(UTC),
                )
            except (CapabilityError, ValueError):
                continue
            options.extend(
                {
                    "tool_key": key,
                    "authority": record.reference.model_dump(mode="json"),
                    "issuer": record.issuer,
                    "expires_at": record.expires_at.isoformat(),
                    "binding": record.binding.model_dump(mode="json"),
                }
                for record in records
            )
        return options

    async def save_selection(
        self, owner: str, session_id: str, body: SelectionPut
    ) -> dict[str, Any]:
        from app.domain.workbench.errors import StaleStateVersion

        eligible = await self.eligible_formal_refs(
            owner, [r.model_dump(mode="json") for r in body.formal_methods]
        )
        async with self.repo.transaction():
            session = await self.services.scope.lock_turn(owner, session_id)
            selected = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            scope = await method_scope(self.repo, owner, session, lock=True)
            if scope or session["wheel"] != "user":
                raise CapabilityError("Use the original task to decide resource access")
            if session.get("archived_at"):
                raise StaleStateVersion("Archived conversations cannot change access")
            if (body.formal_methods or body.programs) and (
                session.get("kind") not in ("chat", "work")
                or session.get("active_task_id")
            ):
                raise CapabilityError(
                    "Program and formal selections require an active chat or work conversation"
                )
            if (
                selected["detail"].get("programs")
                and "programs" not in body.model_fields_set
            ):
                raise StaleStateVersion(
                    "Review the current program choices before saving"
                )
            assets = await self.repo.capability_assets(owner, lock=True)
            if body.programs:
                from app.application.workbench.conversation_programs import (
                    review_selection,
                )

                await review_selection(self.repo, owner, body.programs, saving=True)
            if body.formal_methods:
                from app.application.workbench.formal_session_tools import (
                    FormalSessionTools,
                )

                for reference in body.formal_methods:
                    await FormalSessionTools(self.services).resolve(
                        owner, reference, eligible=eligible
                    )
            by_tool = {
                tool_key(a["id"], t["name"]): (a, t)
                for a in assets
                if a["kind"] == "connection"
                for t in a["detail"].get("tools", [])
            }
            by_id = {a["id"]: a for a in assets if a["kind"] == "skill"}
            chosen = []
            operation_pins = {}
            for key, proof in body.tool_proofs.items():
                if key not in by_tool:
                    raise CapabilityError("Unknown or inaccessible tool")
                asset, tool = by_tool[key]
                pin = operation_pin(asset, self.services.library.operation(asset, tool))
                if selection_proof(key, asset, pin) != proof:
                    raise StaleStateVersion(
                        "Review the current account and operation before selecting"
                    )
                operation_pins[key] = pin
                chosen.append(asset)
            skill_pins = {str(k): v for k, v in body.skill_revisions.items()}
            for key, revision in skill_pins.items():
                if key not in by_id:
                    raise CapabilityError("Unknown or inaccessible skill")
                if by_id[key]["revision"] != revision:
                    raise StaleStateVersion(
                        "Review the current Skill and version before selecting"
                    )
                chosen.append(by_id[key])
            if any(a["status"] != "active" for a in chosen):
                raise CapabilityError("Selected capability is not active")
            # Selecting a guide only pins its version. Connections are a separate
            # choice, even when the guide declares operations for optional steps.
            detail = body.model_dump(
                mode="json", exclude={"revision", "skill_revisions", "tool_proofs"}
            )
            detail.update(
                tools=list(operation_pins),
                operation_pins=operation_pins,
                skill_mode="explicit",
                skills=list(skill_pins),
                skill_snapshot={k: skill_snapshot(by_id[k]) for k in skill_pins},
            )
            detail["bindings"] = {a["id"]: a["revision"] for a in chosen}
            selected = await self.repo.capability_save_selection(
                owner, session_id, body.revision, detail
            )
        return await self.view(owner, session_id, selected)
