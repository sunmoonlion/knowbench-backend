"""Shared user capability management and execution. No credential leaves this boundary."""

from __future__ import annotations

import asyncio
import json
import secrets
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from app.application.ports.capability_services import (
    MethodMarket,
    ScriptExecutor,
    SkillSource,
)
from app.application.ports.mcp import McpPort
from app.application.ports.oauth import AccountTransport, PageRecorder
from app.application.ports.workbench import Cipher, WorkbenchStore
from app.application.workbench import (
    dispatch_adapters,
    dispatch_authority,
    runtime_preparation,
    script_stops,
    skill_script_dispatch,
    skill_script_receipts,
    skill_use,
)
from app.application.workbench.browser_lookup import CloudBrowser
from app.application.workbench.call_policy import (
    authorize_operation,
)
from app.application.workbench.calls import call_context
from app.application.workbench.data_function import DataFunction
from app.application.workbench.gateway_helpers import (
    check_output,
    gateway_scope,
    managed_result,
    registered_helpers,
)
from app.application.workbench.ledger import Ledger
from app.application.workbench.method_access import check_access, declared_access
from app.application.workbench.method_authorizations import (
    permission_status as method_permission_status,
)
from app.application.workbench.method_capabilities import (
    check_runtime_method,
    method_scope,
    selection_issues,
)
from app.application.workbench.method_withdrawal import withdraw_path
from app.application.workbench.operation_labels import account_labels
from app.application.workbench.public_operations import listing_summary
from app.application.workbench.resource_permissions import (
    active_bindings,
    resource_request_id,
)
from app.application.workbench.resource_waits import hold_permission
from app.application.workbench.reviewer_choices import ReviewerChoices
from app.application.workbench.scoped_data_functions import KnowbaseDataClient
from app.application.workbench.skill_programs import programs_for
from app.application.workbench.tokens import TokenIssuer
from app.application.workbench.tool_invocation import (
    ToolInvocation,
    verify_tool_invocation,
)
from app.application.workbench.tool_registry import (
    mcp_catalog,
    operation_accounts,
    operation_evidence,
    registered_call,
)
from app.application.workbench.turn_operations import turn_operations
from app.domain.workbench.call_approval import read_offer
from app.domain.workbench.capabilities import (
    SESSION_TOOL_LIMIT,
    ActionDecision,
    CapabilityError,
    CapabilityOutcomeUnknown,
    ConnectionCreate,
    ConnectionRenew,
    SelectionPut,
    digest,
    disabled_mcp_config,
    external_account,
    public_asset,
    require_open_protocol,
    skill_snapshot,
    tool_key,
)
from app.domain.workbench.connection_credentials import unseal
from app.domain.workbench.connection_oauth import OAuthProvider
from app.domain.workbench.environment_checks import EnvironmentAccess
from app.domain.workbench.errors import Forbidden, WorkbenchError
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.mcp_refresh import selection_current, summary
from app.domain.workbench.mcp_services import McpService
from app.domain.workbench.message_resources import narrow
from app.domain.workbench.method_capabilities import (
    AccessRequirement,
    matches_skill,
    matches_tool,
)
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.operation_defaults import (
    operation_pin,
    reviewed_operation,
    selection_proof,
)
from app.domain.workbench.platform_skills import PublishedSkill
from app.domain.workbench.platform_tools import DATA_PLANNING_TOOLS
from app.domain.workbench.projects import ExecutionScene
from app.domain.workbench.resource_context import Prompt, ResourceWindow
from app.domain.workbench.resource_delegation import ResourceDelegation
from app.domain.workbench.script_pricing import ScriptTariff
from app.domain.workbench.service_functions import FunctionRevision
from app.domain.workbench.skill_dependencies import SkillOperations
from app.domain.workbench.skill_execution import (
    public_call,
)
from app.domain.workbench.skill_package import (
    SkillRead,
    resource_metadata,
    resource_result,
)
from app.domain.workbench.source_licenses import BusinessCoverageReview, SourceLicense
from app.domain.workbench.states import (
    ATTEMPT_TERMINAL,
    TaskState,
    WaitingReason,
    Wheel,
)
from app.domain.workbench.tool_operations import (
    McpOperation,
    OperationCatalog,
)
from app.domain.workbench.tool_registry import (
    ToolRegistration,
    check_session_entry,
)
from app.domain.workbench.tool_schema import schema_validator

if TYPE_CHECKING:
    from app.application.workbench.agent_service import LocalActions
    from app.application.workbench.formal_methods import FormalMethods
    from app.application.workbench.instruction_requests import InstructionRequests


class Capabilities:
    def __init__(
        self,
        repo: WorkbenchStore,
        remote: McpPort,
        cipher: Cipher | None = None,
        *,
        formal_market: MethodMarket | None = None,
        oauth_providers: Sequence[OAuthProvider] = (),
        oauth_transport: AccountTransport | None = None,
        web_origin: str = "",
        runtime_url: str = "",
        skill_source: SkillSource | None = None,
        platform_skills: Mapping[str, PublishedSkill] | None = None,
        script_executor: ScriptExecutor | None = None,
        program_access: tuple[EnvironmentAccess, ...] = (),
        browser_executor: CloudBrowser | None = None,
        link_service: LocalActions | None = None,
        script_material_source: tuple[KnowbaseDataClient, TokenIssuer] | None = None,
        instruction_service: Callable[
            [FormalMethods, str], Awaitable[InstructionRequests]
        ]
        | None = None,
        operations: tuple[McpOperation, ...] | OperationCatalog = (),
        script_tariff: ScriptTariff | None = None,
        source_licenses: tuple[SourceLicense, ...] = (),
        business_reviews: tuple[BusinessCoverageReview, ...] = (),
        resource_delegations: tuple[ResourceDelegation, ...] = (),
        data_function: DataFunction | None = None,
        task_outputs_url: str = "",
        review_policy: ReviewerChoices | None = None,
        resource_windows: tuple[ResourceWindow, ...] = (),
    ) -> None:
        self.repo, self.remote, self.cipher, self.runtime_url = (
            repo,
            remote,
            cipher,
            runtime_url,
        )
        from app.application.workbench.connection_oauth import ConnectionOAuth

        self.oauth = ConnectionOAuth(
            self, oauth_providers, oauth_transport, remote, cipher, web_origin
        )
        self.resource_windows = resource_windows
        self.formal_market = formal_market
        self.task_outputs_url = task_outputs_url
        if task_outputs_url in self.oauth.urls:
            raise ValueError("An OAuth provider cannot claim an internal service URL")
        self.data_function = data_function
        self.skill_source = skill_source
        self.platform_skills = platform_skills or {}
        self.instruction_service = instruction_service
        self.script_executor = script_executor
        self.program_access = program_access
        self.browser_executor = browser_executor
        self.link_service = link_service
        self.script_material_source = script_material_source
        self.operations = OperationCatalog.for_service(operations, script_tariff)
        from app.domain.workbench.resource_delegation import ResourceDelegationCatalog

        self.resource_delegations = ResourceDelegationCatalog(resource_delegations)
        from app.application.workbench.formal_methods import FormalMethods
        from app.domain.workbench.planning_capabilities import host_capabilities

        self.formal_sources = FormalMethods(
            repo,
            market=formal_market,
            planning_runtime=lambda: host_capabilities(
                self.instruction_service is not None,
                self.script_executor is not None,
                self.data_function is not None,
            ),
            operations=operations,
            script_tariff=script_tariff,
            source_licenses=source_licenses,
            business_reviews=business_reviews,
            review_policy=review_policy,
        )

    def operation(self, asset: dict[str, Any], tool: dict[str, Any]) -> McpOperation:
        return reviewed_operation(self.operations, asset, tool)

    def runtime_tools(self, runtime: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Do not rediscover revoked policies through an already-prepared scope."""
        available = {}
        for key, spec in runtime.get("tools", {}).items():
            try:
                check_session_entry(key, spec, probe=bool(runtime.get("formal_probe")))
            except CapabilityError:
                continue
            if spec.get("execution_kind") not in (
                "skill_script",
                "conversation_program",
            ):
                try:
                    kind = (
                        (spec.get("registered_source") or {}).get("kind")
                        if runtime.get("formal_probe")
                        else None
                    )
                    registration = ToolRegistration.discover(
                        kind
                        if kind in ("service_function", "registered_script")
                        else self.oauth.protocols.get(spec.get("service_url"), "mcp"),
                        spec.get("service_url", ""),
                        spec.get("implementation_tool", spec["tool"]),
                    )
                    policy = (
                        self.operations.formal_policy(registration)
                        if kind == "registered_script"
                        else self.operations.require(registration)
                    )
                    if (
                        runtime.get("method")
                        or runtime.get("formal_probe")
                        or spec.get("execution_kind") == "formal_method_model"
                    ):
                        check_access(spec.get("access"), policy)
                except CapabilityError:
                    continue
                if policy.policy_digest != spec.get("operation_digest"):
                    continue
            available[key] = spec
        return available

    async def bearer(
        self, owner: str, asset: dict[str, Any], *, resume: bool = False
    ) -> str | None:
        if asset["detail"].get("auth") == "none":
            return None
        if asset["detail"].get("auth") != "bearer":
            raise CapabilityError("OAuth credentials require a live connection binding")
        record, _ = await self.repo.account_credential(owner, asset, maintenance=resume)
        value = unseal(self.cipher, owner, asset["id"], asset["detail"], record)
        if not isinstance(value, str):
            raise CapabilityError("Expected a bearer credential")
        return value

    async def installation(
        self,
        owner: str,
        kind: Literal["skill", "connection"],
        asset_id: UUID | None,
        revision: int | None,
        *,
        q: str = "",
        after: UUID | None = None,
        service_id: UUID | None = None,
    ) -> dict[str, Any]:
        from app.domain.workbench.errors import NotFound, StaleStateVersion

        if (asset_id is None) != (revision is None):
            raise CapabilityError("Choose an installation and its revision together")
        if (q or after or service_id) and (
            kind != "connection" or asset_id or (service_id and (after or q))
        ):
            raise CapabilityError("Invalid service filters")
        services = []
        next_service = None
        options = []
        asset = selected = None
        if kind == "connection" and not asset_id:
            directory = await self.repo.personal_mcp_services(owner)
            term = q.strip().casefold()
            for s in sorted(
                directory.values(),
                key=lambda spec: (
                    spec.name.casefold() != term,
                    spec.provider.casefold(),
                    spec.service_id,
                ),
            ):
                if service_id and s.service_id != service_id:
                    continue
                if (
                    term
                    and term not in s.name.casefold()
                    and term not in s.purpose.casefold()
                ):
                    continue
                auth = [
                    method
                    for method in s.authentication
                    if method == "none" or self.cipher is not None
                ]
                if not auth or (
                    s.provider_id and s.provider_id not in self.oauth.providers
                ):
                    continue
                services.append(
                    dict(
                        service_id=str(s.service_id),
                        revision=s.revision,
                        name=s.name,
                        provider=s.provider,
                        purpose=s.purpose,
                        authentication=auth,
                        verifies_bearer=bool(s.account_url),
                        locations=list(s.locations),
                        authorization=self.oauth.terms(s.provider_id),
                        accounts=[],
                        protocol="mcp",
                    )
                )
            if after:
                offset = next(
                    (
                        j + 1
                        for j, v in enumerate(services)
                        if v["service_id"] == str(after)
                    ),
                    None,
                )
                if offset is None:
                    raise StaleStateVersion("The directory changed. Read it again.")
                services = services[offset:]
            if len(services) > 12:
                services = services[:12]
                next_service = services[-1]["service_id"]
            if services:
                by_id = {s["service_id"]: s for s in services}
                specs = [directory[uuid.UUID(key)] for key in by_id]
                public = await self.repo.public_mcp_listings(specs)
                for service in specs:
                    by_id[str(service.service_id)]["public_listing"] = listing_summary(
                        public.get(service.service_id)
                    )
                for link in await self.repo.mcp_account_links(owner, list(by_id)):
                    item = by_id[link.pop("service_id")]
                    if item["revision"] == link.pop("service_revision"):
                        item["accounts"].append(link)
        if asset_id or kind == "skill":
            assets = [
                a
                for a in await self.repo.capability_assets(owner)
                if not external_account(a)
            ]
            reviewed = (
                SkillOperations(self.operations, assets) if kind == "skill" else None
            )
            if asset_id:
                selected = next(
                    (
                        a
                        for a in assets
                        if a["id"] == str(asset_id) and a["kind"] == kind
                    ),
                    None,
                )
                if selected is None:
                    raise NotFound("Installation not found")
                if selected["revision"] != revision:
                    raise StaleStateVersion(
                        "Installation changed. Reload the resource list."
                    )
                asset = (
                    reviewed.public_asset(
                        selected,
                        programs=await programs_for(self.repo, owner, [selected]),
                    )
                    if reviewed is not None
                    else public_asset(selected)
                )
            if reviewed is not None:
                options = reviewed.options()
        history = None
        if selected and kind == "skill" and selected["status"] != "disconnected":
            from app.application.workbench.skill_versions import (
                history as edition_history,
            )

            history = edition_history(
                await self.repo.skill_editions(owner, selected["id"])
            )
            if history["pin"]["asset_id"] != selected["id"]:
                raise StaleStateVersion("Review the current installation")
        published_count = None
        if selected and kind == "connection" and selected["detail"].get("service_id"):
            directory = await self.repo.personal_mcp_services(owner)
            spec = directory.get(uuid.UUID(str(selected["detail"]["service_id"])))
            if spec and spec.revision == selected["detail"].get("service_revision"):
                published = (await self.repo.public_mcp_listings([spec])).get(
                    spec.service_id
                )
                if published and published["status"] == "complete":
                    published_count = published["count"]
        evidence = operation_evidence(self.operations, asset, selected)
        if evidence and selected:
            labels = await account_labels(self.repo, owner, [selected])
            prior = (
                await self.repo.wording_history(
                    owner, selected["id"], selected["revision"]
                )
                if any(label.audience == "personal" for label in labels.values())
                else {}
            )
            for key, label in labels.items():
                if key in evidence:
                    evidence[key]["label"] = label
                    if (
                        label.audience == "personal"
                        and evidence[key]["descriptor_digest"] in prior
                    ):
                        evidence[key]["has_wording_turn"] = True
        affected = []
        if selected and (sync := selected.get("mcp_sync")):
            names = set(sync["held"])
            if sync["status"] in ("unknown", "incomplete", "stale"):
                names.update(tool["name"] for tool in selected["detail"]["tools"])
            affected = await self.repo.connected_sessions(
                owner,
                selected["id"],
                {tool_key(selected["id"], name): name for name in names},
            )
        return {
            "asset": asset,
            "history": history,
            "platform_offers": [item.offer for item in self.platform_skills.values()]
            if kind == "skill"
            else [],
            "authorization": self.oauth.terms(
                (selected["detail"].get("oauth") or {}).get("provider_id")
            )
            if selected
            else None,
            "affected_sessions": affected,
            "operation_evidence": evidence,
            "published_count": published_count,
            "refresh": summary(selected),
            "connection_change": await self.repo.mcp_connection_receipt(
                owner, str(asset_id)
            )
            if asset_id and kind == "connection"
            else None,
            "services": services,
            "next_service": next_service,
            "requirements": options,
            "runtime_enabled": bool(self.runtime_url),
            "script_execution_enabled": self.script_executor is not None,
        }

    async def installed_instructions(self, owner: str, asset_id: str) -> str:
        # The installer may inspect their own stored version, including a disabled one.
        data = await self.repo.skill_file(owner, asset_id, "SKILL.md")
        return data.decode("utf-8")

    async def _discover(
        self,
        owner: str,
        url: str,
        token: str | None,
        *,
        record_page: PageRecorder | None = None,
        paired: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        if url in self.oauth.urls:
            raise CapabilityError("This connection requires provider authorization")
        if ops := self.operations.lookup_operations(url):
            if token:
                raise CapabilityError(
                    "An interactive operation cannot accept a credential"
                )
            if paired:
                from app.application.workbench.link_discovery import (
                    discover as local_discover,
                )

                tools = await local_discover(
                    self, owner, ops, paired, record_page=record_page
                )
            else:
                from app.application.workbench.browser_lookup import discover

                tools = await discover(
                    self.browser_executor,
                    [op for op in ops if op.browser],
                    owner,
                    record_page=record_page,
                )
        elif paired:
            raise CapabilityError("The paired connection lost its reviewed binding")
        elif self.task_outputs_url and url == self.task_outputs_url and not token:
            from app.application.workbench.task_output_reader import descriptor

            tools = [descriptor()]
            if record_page:
                await record_page(1, tools, None)
        else:
            tools = await self.remote.discover(url, token, record_page=record_page)
        return mcp_catalog(url, tools).descriptors()

    async def require_service(
        self, owner: str, detail: dict[str, Any], *, lock: bool = False
    ) -> McpService:
        from app.domain.workbench.mcp_services import current_service

        service = current_service(
            await self.repo.personal_mcp_services(owner, lock=lock), detail
        )
        if not service:
            raise CapabilityError("This service is unavailable or has changed")
        return service

    async def bearer_identity(
        self, service: McpService, token: str | None, *, expected: str | None = None
    ) -> dict[str, str]:
        from app.domain.workbench.capabilities import CapabilityReauthRequired

        if not service.account_url or not token:
            if expected:
                raise CapabilityReauthRequired("The account cannot be verified")
            return {}
        subject, label = await self.oauth.account_identity(service, token)
        key = digest([service.account_url, subject])
        if expected and key != expected:
            from app.domain.workbench.capabilities import DifferentAccount

            raise DifferentAccount("Use a new connection for a different account")
        return {"bearer_subject": key, "account_label": label}

    async def create_connection(
        self, owner: str, body: ConnectionCreate, *, handoff: UUID | None = None
    ) -> dict[str, Any]:
        from app.application.workbench.connection_setup import connect

        return await connect(self, owner, body, handoff=handoff)

    async def renew(
        self,
        owner: str,
        asset_id: str,
        body: ConnectionRenew,
        *,
        handoff: UUID | None = None,
    ) -> dict[str, Any]:
        from app.application.workbench.connection_setup import connect

        return await connect(self, owner, body, target=asset_id, handoff=handoff)

    async def selection(self, owner: str, session_id: str) -> dict[str, Any]:
        async with self.repo.transaction():
            await self._locked_session(owner, session_id)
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

    async def _conversation_session(
        self, owner: str, session_id: str
    ) -> dict[str, Any]:
        """Ordinary mutation order: session, then selection, then assets/calls.

        Task-owned paths retain their existing Task locking discipline. A wheel
        change while this lock was awaited must not switch into that lock order.
        """
        session = await self.repo.get_session(
            session_id, owner_actor_id=owner, for_update=True
        )
        if session["wheel"] != "user" or session.get("active_task_id"):
            raise CapabilityError(
                "Conversation execution changed; reload its capability scope"
            )
        return session

    async def eligible_formal_refs(
        self, owner: str, references: list[dict[str, Any]]
    ) -> set[MethodRef]:
        if not references:
            return set()
        subject = await self.repo.subject_of_actor(owner)
        if not subject or self.formal_market is None:
            raise CapabilityError("Formal method market qualification is unavailable")
        return await self.formal_market.eligible_formal_refs(subject, references)

    async def require_formal_use(self, owner: str, reference: dict[str, Any]) -> None:
        if not await self.eligible_formal_refs(owner, [reference]):
            raise Forbidden("This method version is not listed for the owner")

    async def _locked_session(self, owner: str, session_id: str) -> dict[str, Any]:
        """Task (when present) precedes Session, then capability rows.

        Recheck the wheel after waiting: a stale session read cannot cause a
        second Task lock below an already-held Session or Selection lock.
        """
        before = await self.repo.get_session(session_id, owner_actor_id=owner)
        task_id = before.get("active_task_id")
        if task_id:
            await self.repo.get_task(
                str(task_id), owner_actor_id=owner, for_update=True
            )
        session = await self.repo.get_session(
            session_id, owner_actor_id=owner, for_update=True
        )
        if (
            str(session.get("active_task_id")) != str(task_id)
            or session["wheel"] != before["wheel"]
        ):
            raise CapabilityError(
                "Execution ownership changed while locking its capability scope"
            )
        return session

    async def _locked_call_session(
        self, owner: str, call: dict[str, Any]
    ) -> dict[str, Any]:
        if call["detail"].get("program_turn") and call.get("task_id"):
            await self.repo.lock_program_task(owner, call)
        elif call.get("task_id"):
            await self.repo.get_task(
                str(call["task_id"]), owner_actor_id=owner, for_update=True
            )
        return await self.repo.get_session(
            call["session_id"], owner_actor_id=owner, for_update=True
        )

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
                await FormalSessionTools(self).issues(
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
        reviewed = SkillOperations(self.operations, assets)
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
        ) and not self.runtime_url:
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
                resource_delegations=self.resource_delegations,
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
                and runtime_preparation.offers_script(self, asset)
            ],
            "operation_accounts": operation_accounts(
                self.operations,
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
                access = declared_access(scope, self.operation(asset, tool))
                records = self.resource_delegations.options(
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
            session = await self._locked_session(owner, session_id)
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
                    await FormalSessionTools(self).resolve(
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
                pin = operation_pin(asset, self.operation(asset, tool))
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

    async def refresh_method_authority(self, expected: tuple[str, str]) -> None:
        """Persist a resource withdrawal before the runner's ordinary stop guard.

        This transaction must not be nested in a failing MCP request: raising
        after a revoke would otherwise roll it back. Configuration is the local
        operator snapshot; an explicit owner revoke remains database-wide.
        """
        from app.application.workbench.method_authorizations import (
            check_method_permissions,
        )

        async with self.repo.transaction():
            task = await self.repo.get_task(expected[0], for_update=True)
            if str(task.get("active_attempt_id")) != expected[1]:
                return
            owner, session_id = str(task["owner_actor_id"]), str(task["session_id"])
            session = await self.repo.get_session(
                session_id, owner_actor_id=owner, for_update=True
            )
            if str(session.get("active_task_id")) != expected[0]:
                return
            selected = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            runtime = selected["runtime"]
            binding = runtime.get("method") or {}
            if binding.get("attempt_id") != expected[1]:
                return
            attempt = await self.repo.get_attempt(expected[1], for_update=True)
            if attempt["status"] in ATTEMPT_TERMINAL or (attempt.get("refs") or {}).get(
                "permission_revocation"
            ):
                return
            scope = await method_scope(self.repo, owner, session, lock=True)
            if scope is None or scope["context"] != binding.get("context"):
                return
            try:
                await check_method_permissions(
                    self.repo,
                    owner,
                    scope,
                    runtime,
                    resource_delegations=self.resource_delegations,
                )
            except CapabilityError:
                rows = await self.repo.resource_decisions(owner, expected[0])
                await withdraw_path(
                    self.repo,
                    owner,
                    session_id,
                    scope,
                    selected,
                    active_bindings(rows),
                    reason="method_permission_unavailable",
                )

    async def hold_method(self, owner: str, session_id: str) -> bool:
        """Pause before opening an attempt or reserving model budget for missing bindings."""
        async with self.repo.transaction():
            session = await self._locked_session(owner, session_id)
            selected = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            scope = await method_scope(self.repo, owner, session, lock=True)
            if not scope:
                raise CapabilityError("Method task is no longer active")
            view = await self.view(owner, session_id, selected)
            if not view["issues"]:
                return False
            tid = str(scope["task"]["id"])
            entries = active_bindings(await self.repo.resource_decisions(owner, tid))
            context = scope["context"]
            await hold_permission(
                self.repo,
                tid,
                context,
                view["method"]["step_id"],
                request_id=resource_request_id(scope["task"], scope),
                refused=entries.get(context, {}).get("action") == "refuse",
            )
            return True

    async def prepare(
        self,
        owner: str,
        session_id: str,
        *,
        scene: ExecutionScene = ExecutionScene.CONVERSATION,
        previous_gateway: str | None = None,
        result_recipient: str | None = None,
        continuation: str | None = None,
        prompt: Prompt | None = None,
        binding: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        scene = ExecutionScene(scene)
        if (binding is not None or continuation) and (
            scene != ExecutionScene.CONVERSATION
            or (binding is not None and continuation)
        ):
            raise CapabilityError("A user selection cannot alter a managed step")
        if scene == ExecutionScene.METHOD:
            from app.application.workbench.formal_model_calls import FormalModelCalls
            from app.domain.workbench.formal_execution import is_formal_model

            session = await self.repo.get_session(session_id, owner_actor_id=owner)
            if session.get("active_task_id") and is_formal_model(
                await self.repo.get_task(
                    str(session["active_task_id"]), owner_actor_id=owner
                )
            ):
                return await FormalModelCalls(self).prepare(owner, session_id)
        if binding is not None:
            snapshot = narrow(
                binding, await self.repo.capability_selection(owner, session_id)
            )
            current = {
                "revision": snapshot["revision"],
                "method": None,
                "issues": [],
                "formal_methods": snapshot["detail"].get("formal_methods", []),
            }
        else:
            current = await self.selection(owner, session_id)
        if scene == ExecutionScene.CONVERSATION and current["method"]:
            raise CapabilityError("Active method tasks require method execution scope")
        # A task without managed requirements cannot inherit chat authority.
        if scene == ExecutionScene.METHOD and not current["method"]:
            async with self.repo.transaction():
                await self._locked_session(owner, session_id)
                await self.repo.capability_selection(owner, session_id, lock=True)
                await self.repo.capability_runtime(
                    owner, session_id, {"status": "method_managed"}
                )
            return {
                "config": disabled_mcp_config(),
                "inputs": [],
                "revision": None,
            }
        if current["issues"] and scene == ExecutionScene.METHOD:
            raise CapabilityError(
                "Selected capabilities need attention before this turn",
                issues=current["issues"],
            )
        eligible = await self.eligible_formal_refs(
            owner, current.get("formal_methods") or []
        )
        async with self.repo.transaction():
            if scene == ExecutionScene.CONVERSATION:
                session = await self._conversation_session(owner, session_id)
            else:
                session = await self._locked_session(owner, session_id)
            selected = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            if selected["revision"] != current["revision"]:
                raise CapabilityError("Selection changed during preparation")
            effective = narrow(binding, selected) if binding is not None else selected
            temporary_operation = None
            if continuation:
                from app.application.workbench.operation_needs import (
                    continuation_selection,
                )

                effective, temporary_operation = await continuation_selection(
                    self, owner, session_id, selected, continuation
                )
            if binding and binding["mode"] == "none":
                assets = []
                fresh: dict[str, Any] = dict(
                    tools=[],
                    skills=[],
                    formal_methods=[],
                    programs=[],
                    issues=[],
                    skill_mode="explicit",
                    purpose="",
                )
            else:
                assets = await self.repo.capability_assets(owner, lock=True)
                # Recheck under row locks after concurrent disable/refresh.
                fresh = await self.view(owner, session_id, effective, eligible=eligible)
            if fresh["issues"] and scene == ExecutionScene.METHOD:
                raise CapabilityError(
                    "Capability changed during preparation", issues=fresh["issues"]
                )
            if continuation and (fresh["issues"] or len(fresh["tools"]) != 1):
                from app.application.workbench.operation_needs import (
                    ContinuationWithheld,
                )

                raise ContinuationWithheld("not_loaded")
            inputs: list[dict[str, Any]] = []
            formal_methods = runtime_preparation.available_methods(fresh, scene, inputs)
            (
                session,
                method_binding,
                authorized,
            ) = await runtime_preparation.method_authority(
                self, owner, session, session_id, scene, fresh
            )
            tools, packages = runtime_preparation.asset_tools(
                self, assets, fresh, authorized, method_binding, binding=binding
            )
            programs = []
            if scene == ExecutionScene.CONVERSATION and not continuation:
                programs = await runtime_preparation.include_registered(
                    self,
                    owner,
                    formal_methods,
                    eligible,
                    fresh["programs"],
                    tools,
                    inputs,
                )
            from app.application.workbench import turn_inventory

            helpers = await runtime_preparation.helpers_for(
                self,
                owner,
                session,
                session_id,
                scene,
                continuation,
                tools,
                packages,
                allow_request=not binding or binding["mode"] != "none",
            )
            admitted = await turn_inventory.activate(
                self,
                owner,
                session,
                fresh,
                assets,
                tools,
                packages,
                programs,
                helpers,
                inputs,
                method=method_binding,
                binding=binding,
                prompt=prompt,
            )
            tools, packages, programs = (
                admitted.tools,
                admitted.packages,
                admitted.programs,
            )
            helper_names = list(admitted.helpers)
            helper_digests = {
                name: revision.digest for name, revision in admitted.helpers.items()
            }
            inventory, token = runtime_preparation.gateway(
                self.runtime_url,
                method_binding,
                helper_digests,
                tools,
                packages,
                selected,
                previous_gateway,
                admitted.discovery,
            )
            runtime = {
                **gateway_scope(token, result_recipient),
                "inventory": inventory,
                "message": binding,
                "temporary_operation": temporary_operation,
                "load": admitted.report,
                "discovery": admitted.discovery,
                "helper_digests": helper_digests,
                "expires_at": (datetime.now(UTC) + timedelta(hours=24)).isoformat(),
                "selection_revision": selected["revision"],
                "tools": tools,
                "skills": list(packages),
                "skill_mode": fresh["skill_mode"],
                "packages": packages,
                "status": "prepared",
                "method": method_binding,
                "purpose": fresh["purpose"],
            }
            if scene == ExecutionScene.CONVERSATION and not continuation:
                # Freeze this conversation's picks for just this preparation. A
                # late acknowledgement must not consume a later edit.
                runtime["programs"] = programs
            if method_binding:
                await check_runtime_method(
                    self.repo,
                    owner,
                    session,
                    runtime,
                    resource_delegations=self.resource_delegations,
                )
                inputs.append(
                    {
                        "type": "text",
                        "text": "This method step may use only the listed managed capabilities. "
                        "External tool calls wait for user approval and return the actual operation result. "
                        "A refusal, expired approval or unknown outcome is not a successful operation. "
                        "Do not retry an unknown external write automatically. "
                        "Confirmed permission ceilings by tool (guidance only; the host enforces these independently): "
                        + json.dumps(
                            {
                                key: spec["access"]["requirement"]
                                for key, spec in tools.items()
                                if spec.get("access")
                            },
                            ensure_ascii=False,
                        ),
                    }
                )
            await self.repo.capability_runtime(owner, session_id, runtime)
        config = runtime_preparation.gateway_config(
            self.runtime_url,
            session_id,
            token,
            helper_names,
            tools,
            packages,
            method_binding,
        )
        return {
            "config": config,
            "inputs": inputs,
            "revision": selected["revision"],
            "scope_id": runtime["scope_id"],
        }

    async def runtime(self, session_id: str, token: str) -> dict[str, Any]:
        selected = await self.repo.capability_runtime_by_session(session_id)
        runtime = selected["runtime"] if selected else {}
        if (
            not token
            or not selected
            or runtime.get("selection_revision") != selected["revision"]
            or not runtime.get("result_recipient")
            or runtime.get("status") not in ("prepared", "applied")
            or not secrets.compare_digest(
                runtime.get("gateway_hash", ""), digest(token)
            )
            or datetime.fromisoformat(
                runtime.get("expires_at", "1970-01-01T00:00:00+00:00")
            )
            <= datetime.now(UTC)
        ):
            raise Forbidden("Capability execution authorization expired")
        session = await self.repo.get_session(
            session_id, owner_actor_id=selected["owner_actor_id"]
        )
        try:
            if runtime.get("formal_probe"):
                from app.application.workbench.formal_model_calls import (
                    FormalModelCalls,
                )

                await FormalModelCalls(self).scope(
                    selected["owner_actor_id"], session, runtime
                )
            else:
                await check_runtime_method(
                    self.repo,
                    selected["owner_actor_id"],
                    session,
                    runtime,
                    resource_delegations=self.resource_delegations,
                )
        except CapabilityError as exc:
            raise Forbidden(exc.message) from exc
        return selected

    @asynccontextmanager
    async def verified_helper(
        self,
        session_id: str,
        token: str,
        name: str,
        arguments: dict[str, Any],
        meta: dict[str, Any] | None,
    ) -> AsyncIterator[tuple[dict[str, Any], FunctionRevision, ToolInvocation]]:
        # Wait for the runner ACK outside locks. Recheck after serializing with
        # turn completion, selection changes and revocation before returning data.
        await self.verify_invocation(session_id, token, name, arguments, meta)
        async with self.repo.transaction():
            selected = await self.runtime(session_id, token)
            owner = selected["owner_actor_id"]
            await self._locked_session(owner, session_id)
            selected = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            invocation = await self.verify_invocation(
                session_id, token, name, arguments, meta, observe_seconds=0
            )
            revision = (await registered_helpers(self.repo, [name])).get(name)
            if (
                not revision
                or selected["runtime"].get("helper_digests", {}).get(name)
                != revision.digest
            ):
                raise Forbidden("Session tool registration changed; prepare a new turn")
            if not schema_validator(revision.contract.input_schema).is_valid(arguments):
                raise Forbidden("Invalid session tool arguments")
            yield selected, revision, invocation
            if name != "skill_files":
                return
            await self.repo.append_event(
                session_id=session_id,
                kind="tool",
                event_type="capability/resource_read",
                payload={
                    "registered_source": revision.model_dump(exclude={"contract"}),
                    "invocation": invocation.snapshot(),
                    "arguments_digest": digest(arguments),
                    "resource": {
                        "skill_id": arguments["skill_id"],
                        **selected["runtime"]["packages"][arguments["skill_id"]],
                    },
                    "scope_id": selected["runtime"]["scope_id"],
                },
            )

    async def skill_resource(
        self,
        session_id: str,
        token: str,
        arguments: dict[str, Any],
        *,
        meta: dict[str, Any] | None = None,
        listing: bool = False,
    ) -> dict[str, Any]:
        name = "skill_files" if listing else "skill_read"
        async with self.verified_helper(session_id, token, name, arguments, meta) as (
            selected,
            revision,
            invocation,
        ):
            if listing and set(arguments) - {"skill_id", "offset"}:
                raise Forbidden("Invalid skill_files arguments")
            request = SkillRead.model_validate(
                {**arguments, "path": "SKILL.md"} if listing else arguments
            )
            owner = selected["owner_actor_id"]
            runtime = selected["runtime"]
            spec = runtime.get("packages", {}).get(request.skill_id)
            if not spec or request.skill_id not in runtime.get("skills", []):
                raise Forbidden("Skill is outside the selected scope")
            asset = await self.repo.capability_asset(owner, request.skill_id, lock=True)
            if (
                asset["status"] != "active"
                or asset["revision"] != spec["revision"]
                or asset["detail"]["digest"] != spec["digest"]
            ):
                raise Forbidden("Skill changed or was disabled")
            if listing:
                files = asset["detail"]["files"]
                end = min(request.offset + 50, len(files))
                result = {
                    "skill_id": asset["id"],
                    "version": asset["detail"]["version"],
                    "files": files[request.offset : end],
                    "next_offset": end if end < len(files) else None,
                }
                check_output(revision, result)
                return result
            file = resource_metadata(asset["detail"]["files"], request)
            data = await self.repo.skill_file(owner, asset["id"], file["path"])
            result = resource_result(asset["detail"]["version"], file, data, request)
            if result["path"] == "SKILL.md" and request.offset == 0:
                assets = await self.repo.capability_assets(owner)
                available = self.runtime_tools(runtime)
                dependencies = SkillOperations(self.operations, assets).dependencies(
                    asset, available, allowed=skill_use.step_operations(runtime)
                )
                programs = await programs_for(self.repo, owner, [asset])
                result["program_dependencies"] = [
                    {
                        **match,
                        **skill_use.program_link(
                            asset, runtime, available, match, requirement
                        ),
                        "purpose": requirement["purpose"],
                        "trigger": requirement.get("trigger"),
                        "origin": requirement["origin"],
                    }
                    for match, requirement in zip(
                        programs.matches(asset["detail"]),
                        asset["detail"].get("program_requirements", []),
                        strict=True,
                    )
                ]
                result["connection_dependencies"] = [
                    {
                        "service_url": d["service_url"],
                        "tool_name": d["tool_name"],
                        "purpose": d["purpose"],
                        "origin": d["origin"],
                        "status": d["status"],
                        "selected_tools": [
                            c["key"]
                            for c in d["candidates"]
                            if c["key"] in available and c["status"] == "active"
                        ],
                    }
                    for d in dependencies
                ]
            binding = runtime.get("method") or {}
            await self.repo.append_event_once(
                session_id=session_id,
                task_id=binding.get("task_id"),
                attempt_id=binding.get("attempt_id"),
                kind="tool",
                event_type="capability/skill_read",
                same={"invocation": {"key": invocation.key}},
                payload={
                    "invocation": invocation.snapshot(),
                    "registered_source": revision.model_dump(exclude={"contract"}),
                    "method": binding or None,
                    "arguments_digest": digest(arguments),
                    "selection_revision": runtime["selection_revision"],
                    "revision": asset["revision"],
                    "connection_name": asset["name"],
                    "skill_id": asset["id"],
                    "version": asset["detail"]["version"],
                    "digest": asset["detail"]["digest"],
                    "path": result["path"],
                    "sha256": result["sha256"],
                    "scope_id": runtime["scope_id"],
                    "offset": request.offset,
                    **(
                        {
                            "text_end": request.offset + len(result["text"]),
                            "eof": result["next_offset"] is None,
                        }
                        if result.get("text")
                        else {}
                    ),
                },
            )
            check_output(revision, result)
            return result

    async def verify_invocation(
        self,
        session_id: str,
        token: str,
        name: str,
        arguments: dict[str, Any],
        meta: object,
        *,
        observe_seconds: float = 2,
    ) -> ToolInvocation:
        selected = await self.runtime(session_id, token)
        owner = selected["owner_actor_id"]
        session = await self.repo.get_session(session_id, owner_actor_id=owner)
        invocation = await verify_tool_invocation(
            self.repo,
            owner=owner,
            sandbox=str(session["sandbox_id"]),
            server="sunmoon_capabilities",
            name=name,
            arguments=arguments,
            meta=meta,
            session_id=session_id,
            observe_seconds=observe_seconds,
        )
        deadline = asyncio.get_running_loop().time() + observe_seconds
        while True:
            selected = await self.runtime(session_id, token)
            runtime = selected["runtime"]
            ready = runtime.get("status") == "applied"
            if ready and runtime.get("turn_id") != invocation.turn_id:
                raise Forbidden("Capability request belongs to another execution turn")
            binding = runtime.get("method")
            if ready and runtime.get("formal_probe"):
                attempt = await self.repo.attempt_for_runtime_turn(
                    session_id=session_id,
                    thread_id=invocation.thread_id,
                    turn_id=invocation.turn_id,
                )
                if (
                    attempt
                    and str(attempt["id"]) != runtime["formal_probe"]["attempt_id"]
                ):
                    raise Forbidden("Capability request belongs to another model probe")
                ready = attempt is not None
            elif ready and binding:
                attempt = await self.repo.attempt_for_runtime_turn(
                    session_id=session_id,
                    thread_id=invocation.thread_id,
                    turn_id=invocation.turn_id,
                )
                if attempt and str(attempt["id"]) != binding["attempt_id"]:
                    raise Forbidden(
                        "Capability request belongs to another method execution"
                    )
                ready = attempt is not None
            elif ready:
                session = await self.repo.get_session(session_id, owner_actor_id=owner)
                if session["wheel"] != Wheel.user or session.get("active_task_id"):
                    raise Forbidden(
                        "Capability request is not from an accepted user turn"
                    )
                ready = await self.repo.is_accepted_user_turn(
                    session_id=session_id,
                    thread_id=invocation.thread_id,
                    turn_id=invocation.turn_id,
                )
            if ready:
                break
            # Host turn binding and acceptance are recorded after turn/start returns;
            # an MCP HTTP request may arrive first. No work or row lock while waiting.
            if asyncio.get_running_loop().time() >= deadline:
                raise Forbidden("Capability turn has not been verified by the runner")
            await asyncio.sleep(0.05)
        return invocation

    async def request_host_call(
        self, owner: str, task_id: str, attempt_id: str
    ) -> dict[str, Any]:
        from app.application.workbench.formal_host_calls import FormalHostCalls

        return await FormalHostCalls(self).request(owner, task_id, attempt_id)

    async def request_call(
        self,
        session_id: str,
        token: str,
        key: str,
        arguments: dict[str, Any],
        *,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        selected = await self.runtime(session_id, token)
        runtime = selected["runtime"]
        spec = runtime.get("tools", {}).get(key)
        if spec is None:
            if runtime.get("formal_probe"):
                raise Forbidden(
                    "Only the pinned candidate is available to this model probe"
                )
            raise Forbidden("Tool is outside the selected scope")
        check_session_entry(key, spec, probe=bool(runtime.get("formal_probe")))
        if spec.get("execution_kind") == "conversation_program":
            from app.application.workbench import turn_programs

            return await turn_programs.request(
                self, session_id, token, key, arguments, meta
            )
        if spec.get("execution_kind") == "formal_method_model":
            from app.application.workbench.formal_method_calls import FormalMethodCalls

            return await FormalMethodCalls(self).request_model(
                session_id, token, key, arguments, meta=meta
            )
        if selected["runtime"].get("formal_probe"):
            from app.application.workbench.formal_model_calls import FormalModelCalls

            return await FormalModelCalls(self).request(
                session_id, token, key, arguments, meta=meta
            )
        invocation = await self.verify_invocation(
            session_id, token, key, arguments, meta
        )
        selected = await self.runtime(session_id, token)
        owner = selected["owner_actor_id"]
        spec = selected["runtime"].get("tools", {}).get(key)
        if (
            not spec
            or (
                not selected["runtime"].get("method")
                and spec.get("execution_kind") != "skill_script"
                and key not in selected["detail"].get("tools", [])
                and key != selected["runtime"].get("temporary_operation")
            )
            or selected["runtime"].get("selection_revision") != selected["revision"]
        ):
            raise Forbidden("Tool is outside the selected scope")
        connection = await self.repo.capability_asset(owner, spec["source_asset_id"])
        if (
            connection["status"] != "active"
            or connection["revision"] != spec["revision"]
        ):
            raise CapabilityError("Connection changed or was disabled")
        if len(json.dumps(arguments).encode()) > 64000:
            raise CapabilityError("Arguments exceed the limit")
        if spec.get("execution_kind") == "skill_script" and not self.script_executor:
            raise CapabilityError("Skill script executor is unavailable")
        observed = arguments
        arguments, skill_id = skill_use.separate(spec, selected["runtime"], observed)
        registered = registered_call(connection, spec)
        decision = authorize_operation(
            registered,
            arguments,
            paired=connection["detail"].get("paired"),
            operations=self.operations,
            method=bool(selected["runtime"].get("method")),
            access=spec.get("access"),
            operation_digest=spec.get("operation_digest"),
        )
        operation = decision.operation
        if not decision.requires_approval:
            raise CapabilityError("Unexpected managed operation approval policy")
        intent = {
            "invocation": {
                **invocation.snapshot(),
                "result_recipient": selected["runtime"]["result_recipient"],
            },
            "source_asset_id": connection["id"],
            "connection_id": connection["id"]
            if connection["kind"] == "connection"
            else None,
            "revision": connection["revision"],
            "connection_name": connection["name"],
            "account_label": connection["detail"].get(
                "account_label", "隔离云端容器（无联网与本地文件访问）"
            ),
            "purpose": selected["runtime"].get(
                "purpose", selected["detail"].get("purpose", "")
            ),
            "tool": spec["tool"],
            "arguments": arguments,
            "selection_revision": selected["revision"],
            "runtime": selected["runtime"]["token_hash"],
            "method": selected["runtime"].get("method"),
            **({"operation": operation} if operation is not None else {}),
            **(
                {"access": spec.get("access")}
                if selected["runtime"].get("method") and operation is not None
                else {}
            ),
            **(
                {
                    "execution_kind": "skill_script",
                    "script_executor_digest": self.script_executor.target.key,
                }
                if spec.get("execution_kind") == "skill_script" and self.script_executor
                else {}
            ),
        }
        if not intent["purpose"] and intent.get("access"):
            intent["purpose"] = intent["access"]["requirement"]["data_transfer"][
                "purpose"
            ]
        intent.update(
            await read_offer(self.repo, owner, intent, selected["runtime"], key)
        )
        async with self.repo.transaction():
            await self._locked_session(owner, session_id)
            # Serializes duplicate model requests on this session before opening approval.
            locked = await self.repo.capability_selection(owner, session_id, lock=True)
            if (
                locked["revision"] != selected["revision"]
                or locked["runtime"].get("token_hash") != intent["runtime"]
            ):
                raise CapabilityError("The selected authorization changed")
            # Revalidate the scope after acquiring the serialization lock.
            await self.verify_invocation(
                session_id, token, key, observed, meta, observe_seconds=0
            )
            from app.application.workbench import lookup_views

            if view := lookup_views.proposal(locked["runtime"], intent):
                intent["view_basis"] = view
            if skill_id:
                intent["skill_basis"] = await skill_use.basis(
                    self.repo, owner, locked["runtime"], intent, skill_id, registered
                )
            identity = digest(intent)
            existing = await self.repo.capability_call_by_invocation(
                owner, session_id, invocation.key
            )
            if existing:
                if existing["digest"] != identity:
                    raise Forbidden(
                        "Invocation identity was reused for a different operation"
                    )
                return await managed_result(self, locked, existing)
            binding = selected["runtime"].get("method")
            if binding:
                session = await self.repo.get_session(session_id, owner_actor_id=owner)
                await check_runtime_method(
                    self.repo,
                    owner,
                    session,
                    selected["runtime"],
                    lock=True,
                    resource_delegations=self.resource_delegations,
                )
                task = await self.repo.get_task(binding["task_id"])
                if task["state"] == TaskState.WAITING:
                    waits = await self.repo.task_waits(binding["task_id"])
                    if not waits or any(
                        row["kind"] != "tool_approval"
                        or not row["request_id"]
                        or row.get("capability_call_id")
                        or row.get("thread_id") != invocation.thread_id
                        or row.get("turn_id") != invocation.turn_id
                        for row in waits
                    ):
                        raise CapabilityError(
                            "Resolve the current method approval before another operation"
                        )
                elif task["state"] != TaskState.RUNNING or task.get(
                    "active_interaction_id"
                ):
                    raise CapabilityError("The step cannot open an action request")
            call_id = str(uuid.uuid4())
            origin = None
            if intent.get("read_offer_key") and (
                not binding or task["state"] != TaskState.WAITING
            ):
                origin = await self.repo.active_call_read_scope(
                    owner,
                    session_id,
                    intent["read_offer_key"],
                    intent["operation"]["resources"],
                )
            if origin:
                iid, approval_token = None, ""
                intent["read_approval_id"] = origin
                source = await self.repo.capability_call(owner, origin)
                intent["read_approval_until"] = source["read_scope_until"].isoformat()
            else:
                from app.application.workbench.business_approval import action_prompt

                iid, approval_token = await self.record_approval(
                    session_id, binding, action_prompt(call_id, intent), identity
                )
            detail = {**intent, "approval_token": approval_token}
            context = await call_context(
                self.repo, owner, invocation, task_id=(binding or {}).get("task_id")
            )
            call = await self.repo.add_call(
                {
                    **context,
                    "kind": "tool",
                    "origin": "managed",
                    "call_key": invocation.key,
                    "registration_id": registered.tool_id,
                    "registration_digest": registered.descriptor_digest,
                    "id": call_id,
                    "owner_actor_id": owner,
                    "session_id": session_id,
                    "source_asset_id": connection["id"],
                    "connection_id": connection["id"]
                    if connection["kind"] == "connection"
                    else None,
                    "interaction_id": iid,
                    "digest": identity,
                    "status": "dispatching" if origin else "awaiting_approval",
                    "detail": detail,
                }
            )
        if origin:
            done = await self._dispatch_call(owner, call, connection, detail)
            # The user may withdraw the grant while the remote read is in flight.
            # Keep its actual outcome, and release data only to the original scope.
            try:
                return await self.method_call_result(session_id, token, call_id)
            except Forbidden:
                return {
                    "call_id": call_id,
                    "status": "authorization_changed"
                    if done["status"] == "succeeded"
                    else done["status"],
                    "result": None,
                }
        return {
            "call_id": call_id,
            "status": "awaiting_approval",
            "message": "No external operation has run. Await the user's decision in the capability panel; do not report success. Read action_result after approval.",
        }

    async def record_approval(
        self,
        session_id: str,
        binding: dict[str, Any] | None,
        prompt: InteractionPrompt,
        identity: str,
    ) -> tuple[str, str]:
        approval_token = secrets.token_urlsafe(32)
        if binding:
            opened = await Ledger(self.repo).open_interaction(
                binding["task_id"],
                attempt_id=binding["attempt_id"],
                kind="tool_approval",
                prompt=prompt,
                subject_digest=identity,
                waiting_reason=WaitingReason.APPROVAL,
                ttl=timedelta(minutes=15),
            )
            iid, approval_token = opened["interaction_id"], opened["token"]
        else:
            iid = await self.repo.insert_interaction(
                session_id=session_id,
                task_id=None,
                attempt_id=None,
                kind="tool_approval",
                prompt=prompt.model_dump(),
                subject_digest=identity,
                token=approval_token,
                target_state_version=None,
                expires_at=datetime.now(UTC) + timedelta(minutes=15),
            )
        if not binding:
            await self.repo.append_event(
                session_id=session_id,
                kind="approval",
                event_type="interaction/opened",
                payload={
                    "interaction_id": iid,
                    "kind": "tool_approval",
                    "token": approval_token,
                    "subject_digest": identity,
                    "subject": prompt.subject,
                    "prompt": prompt.model_dump(),
                },
            )
        return iid, approval_token

    async def calls(
        self, owner: str, session_id: str, call_id: str | None = None
    ) -> list[dict[str, Any]]:
        from app.application.workbench.business_approval import calls_for_review

        session = await self.repo.get_session(session_id, owner_actor_id=owner)
        calls = await self.repo.capability_calls(owner, session_id, call_id)
        return await calls_for_review(self, owner, session, calls)

    async def method_call_result(
        self, session_id: str, token: str, call_id: str
    ) -> dict[str, Any]:
        """Short polling transaction; no connection is held while the HTTP stream sleeps."""
        selected = await self.runtime(session_id, token)
        call = await self.repo.capability_call(selected["owner_actor_id"], call_id)
        if call["detail"].get("program_turn"):
            from app.application.workbench import turn_programs

            async with self.repo.transaction():
                return await turn_programs.result(self, selected, call)
        if call["detail"].get("execution_kind") == "formal_method_model":
            from app.application.workbench.formal_method_calls import FormalMethodCalls

            return await FormalMethodCalls(self).model_result(
                session_id, token, call_id
            )
        async with self.repo.transaction():
            await self._locked_call_session(selected["owner_actor_id"], call)
            selected = await self.runtime(session_id, token)
            owner = selected["owner_actor_id"]
            call = await self.repo.capability_call(owner, call_id)
            if selected["runtime"].get("formal_probe"):
                from app.domain.workbench.formal_model import (
                    is_probe_call,
                    probe_context,
                    probe_reply,
                )

                bound = selected["runtime"]["formal_probe"]
                if (
                    call["session_id"] != session_id
                    or not is_probe_call(call["detail"])
                    or probe_context(call["detail"]).get("attempt_id")
                    != bound["attempt_id"]
                    or call["detail"].get("runtime")
                    != selected["runtime"]["token_hash"]
                ):
                    raise Forbidden("Operation belongs to another model probe")
                return probe_reply(call)
            if (
                call["session_id"] != session_id
                or call["detail"].get("method") != selected["runtime"].get("method")
                or call["detail"]["runtime"] != selected["runtime"]["token_hash"]
            ):
                raise Forbidden("Operation belongs to another method execution")
            return await managed_result(self, selected, call)

    async def decide(
        self, owner: str, call_id: str, body: ActionDecision
    ) -> dict[str, Any]:
        # The caller supplies only the common approval decision. Dispatch identity
        # comes from the persisted call, never a browser-selected execution mode.
        peek = await self.repo.capability_call(owner, call_id)
        if body.decision == "accept" and peek["status"] == "awaiting_approval":
            require_open_protocol(
                peek["detail"].get("execution_kind", ""),
                peek["detail"].get("tool", {}).get("name", ""),
            )
        if peek["detail"].get("program_turn"):
            from app.application.workbench import turn_programs

            return await turn_programs.decide(self, owner, peek, body)
        if peek["detail"].get("execution_kind") == "formal_method_model":
            from app.application.workbench.formal_method_calls import FormalMethodCalls

            return (await FormalMethodCalls(self).decide(owner, call_id, body))["call"]
        if peek["detail"].get("execution_kind") in (
            "formal_function",
            "formal_mcp",
            "formal_a2a",
            "formal_script",
            "formal_instruction",
            "formal_probe",
        ):
            from app.application.workbench.formal_host_calls import FormalHostCalls

            return await FormalHostCalls(self).decide(owner, peek, body)
        async with self.repo.transaction():
            await self._locked_call_session(owner, peek)
            call = await self.repo.capability_call(owner, call_id, lock=True)
            from app.application.workbench.business_approval import business_response

            response = await business_response(self.repo, owner, call, body)
            if response is None:
                return public_call(call)
            selected = await self.repo.capability_selection(
                owner, call["session_id"], lock=True
            )
            connection = await self.repo.capability_asset(
                owner, call["source_asset_id"], lock=True
            )
            intent = call["detail"]
            if body.decision == "accept":
                await dispatch_authority.check_managed_action(
                    self, owner, call, connection, selected, intent
                )
                if body.remember_read:
                    expiry = datetime.fromisoformat(intent["read_offer_until"])
                    if expiry <= datetime.now(UTC):
                        raise CapabilityError("The read scope has expired")
                    await self.repo.grant_call_read_scope(
                        owner, call_id, intent["read_offer_key"], expiry
                    )
            answered = await Ledger(self.repo).respond_interaction(
                call["interaction_id"],
                token=body.token,
                response=response,
                target_state_version=body.target_state_version,
                owner_actor_id=owner,
                subject_digest=body.subject_digest,
            )
            if intent.get("method") and answered.get("state") != TaskState.WAITING:
                await Ledger(self.repo).transition(
                    intent["method"]["task_id"],
                    TaskState.RUNNING,
                    reason={"resume_active_attempt": intent["method"]["attempt_id"]},
                )
            status = "pending_dispatch" if body.decision == "accept" else "declined"
            await self.repo.update_call(owner, call_id, status, intent)
        if status == "pending_dispatch":
            return await self.dispatch_approved(owner, call_id)
        return public_call(await self.repo.capability_call(owner, call_id))

    async def dispatch_approved(self, owner: str, call_id: str) -> dict[str, Any]:
        from app.application.workbench.approved_dispatch import dispatch

        return await dispatch(self, owner, call_id)

    async def recover_approved(self) -> None:
        for row in await self.repo.pending_dispatches():
            try:
                await self.dispatch_approved(str(row["owner_actor_id"]), str(row["id"]))
            except Exception as exc:
                # One unavailable source cannot starve unrelated decisions.
                # A committed claim has changed status and cannot be requeued.
                await self.repo.record_call_poll(
                    row, "dispatch_check:" + type(exc).__name__[:80], 15
                )

    async def _initial_send(
        self, owner: str, call: dict[str, Any], intent: dict[str, Any]
    ) -> None:
        from app.application.workbench.approved_dispatch import (
            DeferredBeforeSend,
            DispatchHeld,
            envelope,
        )

        try:
            await self._check_before_send(owner, call, intent)
        except DispatchHeld as exc:
            if call.get("interaction_id") or envelope(call):
                raise DeferredBeforeSend() from exc
            raise

    async def _check_before_send(
        self,
        owner: str,
        call: dict[str, Any],
        intent: dict[str, Any],
        *,
        grants: dict[str, Any] | None = None,
        collecting: bool = False,
    ) -> None:
        if grants is None:
            grants = await dispatch_authority.grants(self, owner, intent)
        async with self.repo.transaction():
            await self._locked_call_session(owner, call)
            current = await self.repo.capability_call(owner, call["id"], lock=True)
            if current["detail"].get("execution_kind") == "registry_script":
                from app.application.workbench.source_tasks import check_script_call

                await check_script_call(self, owner, current, collecting=collecting)
                return
            if current["status"] != "dispatching":
                raise CapabilityError("The dispatch receipt changed")
            from app.application.workbench.approved_dispatch import check_control

            await check_control(
                self.repo, owner, current, revision=call.get("dispatch_revision")
            )
            await dispatch_authority.verified_adapter(
                self, owner, current, intent, grants=grants, collecting=collecting
            )

    async def _dispatch_call(
        self,
        owner: str,
        call: dict[str, Any],
        connection: dict[str, Any],
        intent: dict[str, Any],
        knowbase_read: dict[str, Any] | None = None,
        *,
        script_input: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One adapter path; callers must have committed exact approved dispatch."""
        require_open_protocol(
            intent.get("execution_kind", ""), intent.get("tool", {}).get("name", "")
        )
        if external_account(connection):
            require_open_protocol("a2a")
        call_id = call["id"]
        original_intent = digest(intent)
        # Receipt is committed before outbound I/O. No automatic retry after a crash.
        from app.application.workbench.approved_dispatch import (
            DeferredBeforeSend,
            defer_unsent,
        )

        try:
            checked = False

            async def before_send() -> None:
                nonlocal checked
                if checked:
                    raise CapabilityOutcomeUnknown(
                        "This adapter already attempted dispatch"
                    )
                checked = True
                await self._initial_send(owner, call, intent)

            if intent.get("execution_kind") == "formal_script":
                from app.application.workbench.formal_script_execution import dispatch

                await dispatch(self, owner, call, intent, connection)
                return public_call(await self.repo.capability_call(owner, call_id))
            if intent.get("execution_kind") == "skill_script":
                if script_input is None:
                    raise CapabilityError("Script execution is unavailable")
                await skill_script_dispatch.start(
                    self, owner, call, intent, script_input
                )
                # The runner reconciles the asynchronous Job into this same call.
                return public_call(await self.repo.capability_call(owner, call_id))
            result = await dispatch_adapters.invoke(
                self, owner, call, connection, intent, knowbase_read, before_send
            )
            status = "failed" if result.get("isError") else "succeeded"
            intent["result"] = result
        except DeferredBeforeSend:
            return await defer_unsent(self, owner, call, intent)
        except CapabilityOutcomeUnknown as exc:
            status = "unknown"
            intent["result"] = {"message": exc.message}
        except WorkbenchError as exc:
            status = "failed"
            intent["result"] = {"isError": True, "message": exc.message}
        except Exception:
            status = "unknown"
            intent["result"] = {
                "message": "Script submission outcome is unknown; it was not retried. Any created container is bounded by its execution deadline."
                if intent.get("execution_kind") in ("skill_script", "formal_script")
                else "External outcome is unknown. Check the provider before retrying."
            }
        return await self.finish_dispatch(owner, call, original_intent, intent, status)

    async def finish_dispatch(
        self,
        owner: str,
        call: dict[str, Any],
        original_intent: str,
        intent: dict[str, Any],
        status: str,
        *,
        recovered: bool = False,
    ) -> dict[str, Any]:
        call_id = call["id"]
        async with self.repo.transaction():
            await self._locked_call_session(owner, call)
            current = await self.repo.capability_call(owner, call_id, lock=True)
            claim = current["detail"]
            if (
                intent.get("execution_kind") == "skill_script"
                and current["status"] == "dispatching"
            ):
                claim, intent = script_stops.merge_skill_stop(
                    claim, original_intent, intent
                )
            # The timeout sweep can race a real response. It never submits a new
            # request. Accept only this adapter's original, still unanswered claim.
            if (
                current["status"] not in ("dispatching", "unknown")
                or current["status"] == "unknown"
                and (
                    ("result" in current["detail"] and not recovered)
                    or status == "unknown"
                )
                or any(
                    current.get(k) != call.get(k)
                    for k in (
                        "session_id",
                        "call_key",
                        "digest",
                        "parent_call_id",
                        "attempt_id",
                        "task_id",
                        "interaction_id",
                    )
                )
                or digest(claim) != original_intent
            ):
                return public_call(current)
            if call.get("task_id") and call.get("attempt_id"):
                from app.application.workbench.delegation_receipts import record_late
                from app.domain.workbench.states import ATTEMPT_TERMINAL, TASK_TERMINAL

                settled_task = await self.repo.get_task(call["task_id"])
                settled_attempt = await self.repo.get_attempt(call["attempt_id"])
                if (
                    settled_task["state"] in TASK_TERMINAL
                    or settled_attempt["status"] in ATTEMPT_TERMINAL
                ):
                    await record_late(
                        self.repo,
                        settled_task,
                        settled_attempt,
                        call_id,
                        status,
                        intent["result"],
                    )
            await self.repo.update_call(owner, call_id, status, intent)
            if intent.get("execution_kind") == "formal_method_model":
                from app.application.workbench.formal_method_calls import (
                    FormalMethodCalls,
                )

                await FormalMethodCalls(self).record_outcome(owner, call)
            await self.repo.append_event(
                session_id=call["session_id"],
                task_id=call.get("task_id"),
                attempt_id=call.get("attempt_id"),
                kind="tool",
                event_type="capability/action_completed",
                payload={"call_id": call_id, "status": status},
            )
        return public_call(await self.repo.capability_call(owner, call_id))

    async def cancel_script(self, owner: str, call_id: str) -> dict[str, Any]:
        call = await self.repo.capability_call(owner, call_id)
        if call["detail"].get("execution_kind") not in (
            "formal_script",
            "registry_script",
            "skill_script",
        ):
            raise CapabilityError("Only script executions can be stopped here")
        await script_stops.request_stop(self, owner, call)
        return public_call(await self.repo.capability_call(owner, call_id))

    async def reconcile_scripts(self) -> None:
        """Runner-owned receipt collection, cancellation and recovery; never retry execution."""
        if self.script_executor is None:
            return
        from app.application.workbench import metered_script_receipts

        await metered_script_receipts.reconcile(self)
        await skill_script_receipts.reconcile(self)
