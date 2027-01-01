"""Trusted source resolution, validation intake and immutable method admission.

Installation is not incubation. Intake records unmet checks rather than inventing
successful runtime evidence. Only persisted, complete runtime receipts admit a
KnowLab frozen version; the service caller cannot supply its own pass result.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.application.classification_replica import Replica
from app.application.ports.capability_services import MethodMarket
from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.registry_catalog import Installation, SceneRegistry
from app.application.workbench.resource_catalog import SourceCatalog, resource_plan
from app.application.workbench.reviewer_choices import ReviewerChoices
from app.domain.classification import Filter
from app.domain.workbench.capabilities import (
    CapabilityError,
    digest,
    require_open_protocol,
)
from app.domain.workbench.errors import Forbidden, NotFound, RuntimeCapabilityGap
from app.domain.workbench.formal_adapter import function_evidence_adapter
from app.domain.workbench.formal_execution import validate_values
from app.domain.workbench.formal_method_admission_generated import (
    CONTRACT,
    GOVERNANCE_CHECKS,
    FormalMethodSource,
    FormalMethodValidationRequest,
    FormalMethodValidationResult,
    FrozenFormalMethod,
)
from app.domain.workbench.formal_method_compiler_generated import (
    FrozenMethod,
    compile_method,
)
from app.domain.workbench.formal_method_execution_generated import (
    bounded_json,
    fingerprint,
)
from app.domain.workbench.formal_method_generated import (
    CapabilityDeclaration,
    MethodRef,
    Orchestration,
)
from app.domain.workbench.formal_method_plan_generated import review_group
from app.domain.workbench.script_pricing import ScriptTariff
from app.domain.workbench.skill_execution import is_script_path
from app.domain.workbench.skill_package import (
    delivery_files,
    skill_manifest_digest,
    verified_instruction,
)
from app.domain.workbench.source_licenses import (
    BusinessCoverageReview,
    SourceIdentity,
    SourceLicense,
    SourceLicenseCatalog,
)
from app.domain.workbench.tool_operations import McpOperation, OperationCatalog
from app.domain.workbench.tool_registry import (
    ToolRegistry,
    connection_source,
    operation_held,
)


class FormalMethods:
    def __init__(
        self,
        repo: WorkbenchStore,
        *,
        operations: tuple[McpOperation, ...] | OperationCatalog = (),
        market: MethodMarket | None = None,
        script_tariff: ScriptTariff | None = None,
        source_licenses: tuple[SourceLicense, ...] = (),
        review_policy: ReviewerChoices | None = None,
        planning_runtime: Callable[[], dict[str, Any]] | None = None,
        business_reviews: tuple[BusinessCoverageReview, ...] = (),
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.planning_runtime = planning_runtime
        self.review_policy = review_policy
        self.repo = repo
        self.registry = SceneRegistry(self, repo)
        self.market = market
        self.operations = OperationCatalog.for_service(operations, script_tariff)
        self.source_licenses = SourceLicenseCatalog(tuple(source_licenses))
        self.business_reviews = tuple(business_reviews)
        self.now = now or (lambda: datetime.now(UTC))

    @staticmethod
    def require_supported_graph(draft):
        graph = draft.definition.procedure
        if draft.source is not None:
            require_open_protocol(draft.source.kind)
        if not isinstance(graph, Orchestration):
            require_open_protocol(graph.implementation.kind)
        if (
            isinstance(graph, Orchestration)
            and graph.collaboration
            and not review_group(graph)
        ):
            raise RuntimeCapabilityGap("Runner lacks isolated collaboration execution")

    def business_review(self, subject, method_id, draft, suite_digest):
        if draft.source is None and not isinstance(
            draft.definition.procedure, Orchestration
        ):
            return None
        key = (
            subject,
            method_id,
            draft.definition.digest(),
            draft.source.fingerprint() if draft.source else None,
            suite_digest,
        )
        matches = [
            r
            for r in self.business_reviews
            if (
                r.subject,
                r.method_id,
                r.definition_digest,
                r.source_digest,
                r.suite_digest,
            )
            == key
            and self.now() < r.expires_at
        ]
        return matches[0] if len(matches) == 1 else None

    async def _owner(self, subject: str) -> str:
        actor = await self.repo.actor_for_subject(subject)
        if actor is None:
            raise NotFound("The author has not connected a workbench account")
        return actor

    def _sources(
        self, asset: dict[str, Any], subject: str, *, now: datetime
    ) -> list[FormalMethodSource]:
        if asset["status"] != "active":
            return []
        detail = asset["detail"]
        common = {
            "asset_id": asset["id"],
            "asset_revision": asset["revision"],
            # Installation detail and author assertions never grant rights.
            "license_basis": "pending",
        }
        if asset["kind"] == "connection":
            protocol = connection_source(asset)
            if protocol == "a2a":
                return []
            result = []
            catalog = ToolRegistry.snapshot(
                protocol, detail["url"], detail.get("tools", [])
            )
            for registered in catalog.registrations():
                if operation_held(asset, registered.name):
                    continue
                try:
                    policy = self.operations.reviewed(registered)
                    policy.require_location(detail)
                except CapabilityError:
                    continue
                result.append(
                    FormalMethodSource.model_validate(
                        {
                            **common,
                            "kind": protocol,
                            "source": detail["url"],
                            "version": policy.version,
                            **policy.formal_fields(),
                            "digest": "sha256:" + registered.descriptor_digest,
                            "entry": registered.name,
                        }
                    )
                )
            return self._licensed_sources(result, subject, now=now)
        if asset["kind"] != "skill":
            return []
        fingerprint = skill_manifest_digest(detail["files"])
        source = "skill:" + str(asset["id"])
        entries = [
            FormalMethodSource(
                **common,
                kind="skill_instruction",
                source=source,
                version=detail["version"],
                digest=fingerprint,
                entry="SKILL.md",
            )
        ]
        for file in detail.get("files", []):
            if is_script_path(file["path"]):
                entries.append(
                    FormalMethodSource(
                        **common,
                        kind="skill_script",
                        source=source,
                        version=detail["version"],
                        digest=fingerprint,
                        entry=file["path"],
                    )
                )
        return self._licensed_sources(entries, subject, now=now)

    def _licensed_sources(
        self, sources: list[FormalMethodSource], subject: str, *, now: datetime
    ) -> list[FormalMethodSource]:
        result = []
        for source in sources:
            identity = SourceIdentity.model_validate(
                source.model_dump(
                    include={"kind", "source", "version", "digest", "entry"}
                )
            )
            record = self.source_licenses.executable(subject, identity, now=now)
            if record is not None:
                source = source.model_copy(
                    update={
                        "license_basis": record.basis,
                        "delivery_terms": record.delivery_terms
                        if record.rights.deliver
                        else None,
                    }
                )
            result.append(source)
        return result

    async def sources(
        self,
        subject: str,
        classification: Filter | None = None,
        client: Replica | None = None,
    ) -> SourceCatalog:
        plan = await resource_plan(classification, client)
        return await self.registry.sources(subject, plan)

    async def _source(
        self, owner: str, subject: str, source: FormalMethodSource | None
    ) -> bool:
        if source is None:
            return True
        require_open_protocol(source.kind)
        if source.kind in ("registered_script", "registered_instruction"):
            await self.registry.check_direct_source(owner, source)
            return True
        if source.kind == "service_function":
            identity = SourceIdentity(
                kind=source.kind,
                source=source.source,
                entry=source.entry,
                version=source.version,
                digest=source.digest,
            )
            record = self.source_licenses.executable(subject, identity, now=self.now())
            if (
                record is None
                or record.basis != source.license_basis
                or not await self.repo.incubation_function_revisions([identity])
            ):
                raise CapabilityError(
                    "Service function registration or incubation license changed"
                )
            from app.domain.workbench.data_function import require_data_source

            require_data_source(source)
            return True
        if source.lookup and source.asset_id is None:
            raise CapabilityError("Choose a reviewed lookup connection for this run")
        if source.asset_id is None:
            # Platform implementations need their own reviewed source records;
            # being built in does not exempt them from incubation.
            raise CapabilityError(
                "Platform implementation has no incubation source record"
            )
        asset = await self._installed_source(owner, subject, source)
        if source.license_basis == "pending":
            return False
        if source.is_instruction:
            await self._instruction_text(owner, asset)
        return True

    async def _installed_source(self, owner, subject, source):
        asset = await self.repo.capability_asset(owner, str(source.asset_id), lock=True)
        if source not in self._sources(asset, subject, now=self.now()):
            raise CapabilityError(
                "Installed source changed, is unavailable or belongs to another author"
            )
        return asset

    async def _instruction_text(self, owner, asset):
        data = await self.repo.skill_file(owner, str(asset["id"]), "SKILL.md")
        return verified_instruction(asset["detail"]["files"], data)

    async def instruction_source(
        self, owner: str, subject: str, source: FormalMethodSource
    ) -> tuple[dict[str, Any], str]:
        if source.kind == "registered_instruction":
            revision = await self.registry.read_direct_source(owner, source)
            return self.registry.registered_asset(source, revision), revision.content
        asset = await self._installed_source(owner, subject, source)
        if any(
            asset["detail"].get(key)
            for key in ("tool_requirements", "program_requirements")
        ):
            raise CapabilityError(
                "The Skill requires tools outside this instruction trial"
            )
        return asset, await self._instruction_text(owner, asset)

    async def prepare_instruction_trial(self, subject, run_id, arguments, *, caller):
        """Resolve a retained, single-turn host draft and its inputs for a local rehearsal."""
        async with self.repo.transaction():
            owner = await self._owner(subject)
            row = await self.repo.formal_validation(owner, str(run_id), lock=True)
            if row is None or row["caller"] != caller:
                raise NotFound("Formal method validation run not found")
            req = FormalMethodValidationRequest.model_validate(row["request"])
            source = req.draft.source
            definition = req.draft.definition
            step = definition.procedure
            if (
                row["result"].get("status") != "pending"
                or str(req.run_id) != str(run_id)
                or req.owner_subject != subject
                or digest(row["request"]) != row["request_digest"]
                or source is None
                or not source.is_instruction
                or source.license_basis == "pending"
                or req.draft.allowed_callers != ("host",)
                or step.kind != "direct"
                or step.max_model_turns != 1
                or req.dependencies
                or definition.access_requirements
                or definition.what_requires_approval
                or step.implementation.requirement_ids
            ):
                raise CapabilityError(
                    "The trial needs a licensed single-turn instruction with no tools"
                )
            _, entry = await self.instruction_source(owner, subject, source)
            bounded_json(arguments)
            validate_values(step.inputs, arguments)
            return req, entry

    async def dependency(self, owner, reference, *, shared=True, grants=None):
        return await self.registry.dependency(
            owner, reference, shared=shared, grants=grants
        )

    async def binding_options(
        self,
        owner: str,
        frozen: FrozenFormalMethod,
        *,
        preloaded_sources: list[Installation] | None = None,
    ) -> tuple[dict[UUID, Installation], UUID | None]:
        from app.domain.workbench.formal_execution import same_implementation

        if preloaded_sources is None:
            preloaded_sources = await self.registry.binding_sources(owner)
        options = {
            source.asset_id: (source, name, account)
            for source, name, account in preloaded_sources
            if source.asset_id is not None
            and same_implementation(frozen.draft.source, source)
        }
        preferred = await self.repo.incubation_asset(owner, frozen.reference)
        selected = preferred
        if selected is None and len(options) == 1:
            selected = next(iter(options))
        return options, selected if selected in options else None

    async def bind_tool(self, owner, frozen, grant):
        from app.domain.workbench.formal_execution import IncubationBinding

        options, selected = await self.binding_options(owner, frozen)
        if selected is None:
            raise CapabilityError(
                "Select a matching licensed installation for this tool"
            )
        return IncubationBinding(
            reference=frozen.reference,
            listing_id=grant.listing_id,
            source=options[selected][0],
        )

    async def choose_incubation_asset(self, subject, reference, asset_id, revision):
        from app.application.workbench.formal_method_catalog import FormalMethodCatalog

        async with self.repo.transaction(independent=True):
            owner = await self._owner(subject)
            owned = await self.repo.formal_method(
                owner, str(reference.method_id), reference.version
            )
        grant = None if owned else await self.registry.shared_grant(subject, reference)
        if not grant:
            raise Forbidden("A shared-tool permission is required")
        async with self.repo.transaction():
            if await self._owner(subject) != owner:
                raise Forbidden("The author account changed")
            frozen = await FormalMethodCatalog(
                self.repo, self, self.operations
            ).shared_tool(grant)
            self.require_supported_graph(frozen.draft)
            options, _ = await self.binding_options(owner, frozen)
            if (
                asset_id not in options
                or options[asset_id][0].asset_revision != revision
            ):
                raise CapabilityError("The selected installation changed")
            await self.repo.select_incubation_asset(owner, reference, asset_id)
        return {
            "reference": reference.model_dump(mode="json"),
            "asset_id": str(asset_id),
            "revision": revision,
        }

    async def shared_tools(
        self,
        subject: str,
        *,
        reference: MethodRef | None = None,
        after: str | None = None,
        limit: int = 30,
        declaration: CapabilityDeclaration | None = None,
        goal: str | None = None,
    ) -> dict[str, Any]:
        return await self.registry.shared_tools(
            subject,
            reference=reference,
            after=after,
            limit=limit,
            declaration=declaration,
            goal=goal,
        )

    async def _compile(
        self,
        owner: str,
        method_id,
        definition,
        *,
        documents=None,
        grants=None,
        variant=None,
    ):
        resolved: dict = {}

        async def collect(current, path=()):
            if len(path) >= 16 or len(resolved) > 1000:
                raise CapabilityError("Method dependency expansion limit")
            if not isinstance(current.procedure, Orchestration):
                return
            for step in current.procedure.steps:
                for ref in step.candidates:
                    if ref.method_id in path or ref.method_id == method_id:
                        raise CapabilityError("Cyclic formal method dependency")
                    key = (ref.method_id, ref.version)
                    if key in resolved:
                        if resolved[key].reference != ref:
                            raise CapabilityError(
                                "One frozen version has conflicting digests"
                            )
                        continue
                    frozen, _ = await self.dependency(
                        owner, ref, shared=documents is None, grants=grants
                    )
                    if documents is not None:
                        documents.append(frozen)
                    resolved[key] = FrozenMethod(
                        ref,
                        frozen.draft.definition,
                        is_variant=bool(frozen.draft.variant),
                    )
                    await collect(frozen.draft.definition, (*path, ref.method_id))

        await collect(definition)
        try:
            return compile_method(method_id, definition, resolved, variant=variant)
        except ValueError as exc:
            raise CapabilityError(str(exc)) from exc

    async def check_delivery_source(
        self,
        owner,
        frozen,
        run=None,
        *,
        market=True,
        internal_dependency: bool = False,
    ):
        source = frozen.draft.source
        if (
            internal_dependency
            and frozen.visibility == "private"
            and source is not None
            and source.kind
            in ("registered_script", "registered_instruction", "service_function")
        ):
            if (
                not frozen.validation.execution
                or not (GOVERNANCE_CHECKS <= set(frozen.validation.checks))
                or not frozen.validation.execution.covers_callers(("host",))
            ):
                raise Forbidden(
                    "Internal private leaf lacks complete execution validation"
                )
            run = run or await self.repo.formal_validation(
                owner, str(frozen.validation.run_id)
            )
            evidence = (run or {}).get("execution_evidence") or {}
            expected_adapter = (
                "knowbench/formal-script-host/v1"
                if source.kind == "registered_script"
                else "knowbench/formal-instruction-host/v1"
                if source.kind == "registered_instruction"
                else function_evidence_adapter(frozen.draft)
            )
            if (
                fingerprint(evidence) != frozen.validation.execution.evidence_digest
                or evidence.get("adapter") != expected_adapter
            ):
                raise Forbidden(
                    "Internal private leaf lacks verified execution evidence"
                )
            if not await self._source(owner, frozen.owner_subject, source):
                raise Forbidden("Internal private leaf source is unavailable")
            return
        if market:
            if frozen.visibility != "public" or not frozen.validation.execution:
                raise Forbidden("Version has no public validation")
            run = run or await self.repo.formal_validation(
                owner, str(frozen.validation.run_id)
            )
            review = self.business_review(
                frozen.owner_subject,
                frozen.reference.method_id,
                frozen.draft,
                frozen.validation.execution.suite_digest,
            )
            evidence = (run or {}).get("execution_evidence") or {}
            if (
                not review
                or evidence.get("business_review_digest") != review.fingerprint
                or fingerprint(evidence) != frozen.validation.execution.evidence_digest
            ):
                raise Forbidden("Business coverage review is missing or has changed")
        if source is None:
            return
        if source.is_registered:
            raise Forbidden("Owner-registered sources have no reviewed delivery rights")
        if not await self._source(owner, frozen.owner_subject, source):
            raise Forbidden("Source is unavailable")
        identity = SourceIdentity.model_validate(
            source.model_dump(include={"kind", "source", "version", "digest", "entry"})
        )
        record = self.source_licenses.executable(
            frozen.owner_subject, identity, now=self.now()
        )
        if (
            not record
            or not record.rights.deliver
            or (source.kind.startswith("skill_") and not source.delivery_terms)
        ):
            raise Forbidden("Source has no reviewed delivery right")

    async def self_review_outputs(self, subject, reference):
        """Return only verified test outputs to the authenticated incubator on author submission."""
        import json

        async with self.repo.transaction():
            owner = await self._owner(subject)
            row = await self.repo.formal_method(
                owner, str(reference.method_id), reference.version
            )
            if not row or row["caller"] != "knowlab":
                raise NotFound("Registered version not found")
            frozen = FrozenFormalMethod.model_validate(row["document"])
            if frozen.reference != reference or frozen.owner_subject != subject:
                raise Forbidden("Different registered version")
            run = await self.repo.formal_validation(
                owner, str(frozen.validation.run_id)
            )
            evidence = (run or {}).get("execution_evidence")
            execution = frozen.validation.execution
            samples = []
            size = 0
            complete = bool(
                execution
                and evidence
                and fingerprint(evidence) == execution.evidence_digest
            )
            if complete and evidence is not None:
                for case in evidence["cases"]:
                    result = case["result"]
                    if not case["validated"]:
                        complete = False
                        break
                    if (
                        result["outcome"] != "succeeded"
                        and case.get("outputs_digest") is None
                    ):
                        continue
                    key = f"{result['case_id']}:{result['repetition']}"
                    outputs = case.get("outputs")
                    if outputs is None:
                        outputs = await self.repo.get_test_case_outputs(
                            str(frozen.validation.run_id), key
                        )
                    if not isinstance(outputs, dict) or digest(outputs) != case.get(
                        "outputs_digest"
                    ):
                        complete = False
                        break
                    artifacts = [outputs]
                    for step in case.get("steps", []):
                        artifacts.extend(
                            step[k] for k in ("outputs", "method_outputs") if k in step
                        )
                    sample = {
                        "case_id": result["case_id"],
                        "repetition": result["repetition"],
                        "status": result["status"],
                        "steps": [{"artifact": v} for v in artifacts],
                    }
                    size += len(json.dumps(sample, ensure_ascii=False).encode())
                    if size > 1024 * 1024:
                        complete = False
                        break
                    samples.append(sample)
            return {
                "owner_subject": subject,
                "reference": reference.model_dump(mode="json"),
                "run_id": str(frozen.validation.run_id),
                "samples": samples if complete else [],
            }

    async def delivery(
        self, subject, reference, *, market, skill=None, include_kind=False
    ):
        async with self.repo.transaction():
            owner = await self._owner(subject)
            row = await self.repo.formal_method(
                owner, str(reference.method_id), reference.version
            )
            if not row or row["caller"] != "knowlab":
                raise NotFound("Formal method not found")
            root = FrozenFormalMethod.model_validate(row["document"])
            if root.reference != reference or root.owner_subject != subject:
                raise Forbidden("Different frozen version")
            documents = [root]
            await self._compile(
                owner,
                reference.method_id,
                root.draft.definition,
                documents=documents,
                variant=root.draft.variant,
            )
            locks = []
            selected = None
            for method in sorted(
                documents,
                key=lambda m: str(m.draft.source.asset_id) if m.draft.source else "",
            ):
                if method.owner_subject != subject:
                    raise Forbidden("Dependency is owned by another author")
                await self.check_delivery_source(
                    owner,
                    method,
                    market=market,
                    internal_dependency=(method.reference != root.reference),
                )
            for method in sorted(
                documents, key=lambda m: (m.reference.method_id, m.reference.version)
            ):
                source = method.draft.source
                locks.append(
                    {
                        "reference": method.reference.model_dump(mode="json"),
                        "source_digest": source.fingerprint() if source else None,
                    }
                )
                if (
                    method.reference == skill
                    and source
                    and source.kind.startswith("skill_")
                ):
                    selected = source
            result = {
                "contract": "knowbench/formal-method-delivery/v1",
                "owner_subject": subject,
                "reference": reference.model_dump(mode="json"),
                "delivery_digest": "sha256:" + digest(locks),
                "title": root.draft.definition.capability_declaration.title,
                "purpose": root.draft.definition.capability_declaration.purpose,
                "skill_dependencies": [
                    {
                        "method": m.reference.model_dump(mode="json"),
                        "version": m.draft.source.version,
                        "manifest_digest": m.draft.source.digest,
                        "terms": m.draft.source.delivery_terms.model_dump(mode="json"),
                    }
                    for m in documents
                    if m.draft.source and m.draft.source.delivery_terms
                ],
            }
            if include_kind:
                from app.domain.workbench.formal_method_compiler_generated import (
                    implementation_kind,
                )
                from app.domain.workbench.formal_method_generated import (
                    build_public_intake_mode,
                    extract_public_contract,
                )

                result["method_kind"] = implementation_kind(
                    root.draft.definition.procedure.kind
                )
                if root.draft.variant is not None:
                    result["variant"] = root.draft.variant.model_dump(mode="json")
                intake_modes = []
                variant_receipts = []
                if (
                    market
                    and skill is None
                    and root.draft.variant is None
                    and root.draft.definition.procedure.kind == "direct"
                ):
                    v_rows = await self.repo.formal_variants_of_method(
                        owner,
                        str(reference.method_id),
                        reference.version,
                        public_only=True,
                    )
                    for v_row in v_rows:
                        v_root = FrozenFormalMethod.model_validate(v_row["document"])
                        if (
                            v_root.owner_subject != subject
                            or v_root.draft.variant is None
                            or v_root.draft.variant.variant_of != reference
                        ):
                            continue
                        v_docs = [v_root]
                        await self._compile(
                            owner,
                            v_root.reference.method_id,
                            v_root.draft.definition,
                            documents=v_docs,
                            variant=v_root.draft.variant,
                        )
                        for v_method in sorted(
                            v_docs,
                            key=lambda m: (
                                str(m.draft.source.asset_id) if m.draft.source else ""
                            ),
                        ):
                            if v_method.owner_subject != subject:
                                raise Forbidden(
                                    "Variant dependency is owned by another author"
                                )
                            await self.check_delivery_source(
                                owner,
                                v_method,
                                market=True,
                                internal_dependency=(
                                    v_method.reference != v_root.reference
                                ),
                            )
                        v_locks = [
                            {
                                "reference": m.reference.model_dump(mode="json"),
                                "source_digest": m.draft.source.fingerprint()
                                if m.draft.source
                                else None,
                            }
                            for m in sorted(
                                v_docs,
                                key=lambda m: (
                                    m.reference.method_id,
                                    m.reference.version,
                                ),
                            )
                        ]
                        v_decl = v_root.draft.definition.capability_declaration
                        v_vb = v_root.draft.variant
                        intake_modes.append(
                            build_public_intake_mode(
                                v_root.reference,
                                v_root.draft.definition,
                                variant_kind=v_vb.variant_kind,
                                label=v_vb.label,
                            )
                        )
                        variant_receipts.append(
                            {
                                "reference": v_root.reference.model_dump(mode="json"),
                                "delivery_digest": "sha256:" + digest(v_locks),
                                "title": v_decl.title,
                                "purpose": v_decl.purpose,
                                "method_kind": "expert",
                                "public_contract": extract_public_contract(
                                    v_root.draft.definition
                                ).model_dump(mode="json"),
                                "variant": v_vb.model_dump(mode="json"),
                                "skill_dependencies": [
                                    {
                                        "method": m.reference.model_dump(mode="json"),
                                        "version": m.draft.source.version,
                                        "manifest_digest": m.draft.source.digest,
                                        "terms": m.draft.source.delivery_terms.model_dump(
                                            mode="json"
                                        ),
                                    }
                                    for m in v_docs
                                    if m.draft.source and m.draft.source.delivery_terms
                                ],
                            }
                        )
                result["public_contract"] = extract_public_contract(
                    root.draft.definition,
                    intake_modes=tuple(intake_modes),
                ).model_dump(mode="json")
                if variant_receipts:
                    result["variants"] = variant_receipts
            if skill is not None:
                if not market or selected is None or not selected.delivery_terms:
                    raise NotFound("Skill is not part of the frozen method")
                asset_id = str(selected.asset_id)
                asset = await self.repo.capability_asset(owner, asset_id, lock=True)
                files = asset["detail"]["files"]
                contents = await self.repo.skill_package_files(owner, asset_id)
                result["package"] = {
                    "method": skill.model_dump(mode="json"),
                    "version": selected.version,
                    "manifest_digest": selected.digest,
                    "terms": selected.delivery_terms.model_dump(mode="json"),
                    "files": delivery_files(files, contents),
                }
            return result

    async def validate(
        self, request: FormalMethodValidationRequest, *, caller: str, grants=None
    ):
        self.require_supported_graph(request.draft)
        if grants is None and request.dependencies:
            async with self.repo.transaction(independent=True):
                actor = await self._owner(request.owner_subject)
                prior = await self.repo.formal_validation(actor, str(request.run_id))
            grants = (
                {}
                if prior
                else await self.registry.request_grants(
                    request.owner_subject, request.dependencies
                )
            )
        async with self.repo.transaction():
            owner = await self._owner(request.owner_subject)
            prior = await self.repo.formal_validation(
                owner, str(request.run_id), lock=True
            )
            document = request.model_dump(mode="json", by_alias=True)
            fingerprint = digest(document)
            if prior is not None:
                if prior["caller"] != caller or prior["request_digest"] != fingerprint:
                    raise CapabilityError(
                        "Validation run identity belongs to another request"
                    )
                return FormalMethodValidationResult.model_validate(
                    prior["result"]
                ).model_dump(mode="json")
            licensed = await self._source(
                owner, request.owner_subject, request.draft.source
            )
            compilation = await self._compile(
                owner,
                request.method_id,
                request.draft.definition,
                grants=grants,
                variant=request.draft.variant,
            )
            if set(request.dependencies) != set(compilation.dependencies):
                raise CapabilityError("Validation must include every frozen candidate")
            checks = {"definition", "dependencies"}
            if licensed:
                checks.add("source")
            result = FormalMethodValidationResult.model_validate(
                {
                    "contract": CONTRACT,
                    "run_id": request.run_id,
                    "status": "pending",
                    "receipt": None,
                    "missing_checks": sorted(GOVERNANCE_CHECKS - checks),
                    "details": [
                        "Definition and frozen dependencies checked; runtime governance and outcome evidence is still required."
                    ]
                    + (
                        []
                        if licensed
                        else ["Source execution rights have not been verified."]
                    ),
                }
            )
            row = await self.repo.insert_formal_validation(
                {
                    "run_id": str(request.run_id),
                    "owner_actor_id": owner,
                    "caller": caller,
                    "request_id": str(request.request_id),
                    "request_digest": fingerprint,
                    "request": document,
                    "result": result.model_dump(mode="json"),
                }
            )
            return row["result"]

    async def validation(self, subject: str, run_id: str, *, caller: str):
        async with self.repo.transaction():
            owner = await self._owner(subject)
            row = await self.repo.formal_validation(owner, run_id)
            if row is None or row["caller"] != caller:
                raise NotFound("Validation run not found")
            return FormalMethodValidationResult.model_validate(
                row["result"]
            ).model_dump(mode="json")

    async def register(self, frozen: FrozenFormalMethod, *, caller: str):
        self.require_supported_graph(frozen.draft)
        grants = {}
        if frozen.validation.dependencies:
            async with self.repo.transaction(independent=True):
                actor = await self._owner(frozen.owner_subject)
                prior = await self.repo.formal_method(
                    actor, str(frozen.reference.method_id), frozen.reference.version
                )
            if not prior:
                grants = await self.registry.request_grants(
                    frozen.owner_subject, frozen.validation.dependencies
                )
        async with self.repo.transaction():
            owner = await self._owner(frozen.owner_subject)
            existing = await self.repo.formal_method(
                owner, str(frozen.reference.method_id), frozen.reference.version
            )
            if existing is not None:
                if existing["caller"] != caller or existing[
                    "document"
                ] != frozen.model_dump(mode="json", by_alias=True):
                    raise Forbidden("Frozen method identity is immutable")
                return {
                    "reference": frozen.reference.model_dump(mode="json"),
                    "owner_subject": frozen.owner_subject,
                    "status": "registered",
                }
            run = await self.repo.formal_validation(
                owner, str(frozen.validation.run_id), lock=True
            )
            if run is None or run["caller"] != caller:
                raise NotFound("Validation run not found")
            request = FormalMethodValidationRequest.model_validate(run["request"])
            result = FormalMethodValidationResult.model_validate(run["result"])
            if (
                result.status != "passed"
                or result.receipt != frozen.validation
                or request.draft != frozen.draft
                or request.method_id != frozen.reference.method_id
                or request.owner_subject != frozen.owner_subject
                or request.request_id != frozen.validation.request_id
                or request.workdraft_id != frozen.validation.workdraft_id
                or request.revision != frozen.validation.revision
                or request.run_id != frozen.validation.run_id
                or frozen.reference.digest != request.draft.definition.digest()
            ):
                raise Forbidden(
                    "Frozen method does not match a completed trusted validation"
                )
            if frozen.validation.execution is not None:
                evidence = run.get("execution_evidence")
                if not evidence or (
                    fingerprint(evidence) != frozen.validation.execution.evidence_digest
                    or evidence.get("request_digest")
                    != frozen.validation.execution.request_digest
                ):
                    raise Forbidden(
                        "Execution evidence is missing or differs from the receipt"
                    )
            if (
                frozen.draft.source
                and frozen.draft.source.kind == "registered_script"
                and (run.get("execution_evidence") or {}).get("adapter")
                != "knowbench/formal-script-host/v1"
            ):
                raise Forbidden(
                    "Registered script methods require verified script execution"
                )
            if frozen.draft.source and frozen.draft.source.kind == "service_function":
                if (
                    frozen.validation.execution is None
                    or frozen.visibility != "private"
                    or (run.get("execution_evidence") or {}).get("adapter")
                    != function_evidence_adapter(frozen.draft)
                ):
                    raise Forbidden(
                        "Function registration requires private function execution evidence for the declared callers"
                    )
            if frozen.draft.source and frozen.draft.source.is_instruction:
                if (
                    frozen.visibility != "private"
                    or frozen.validation.execution is None
                    or (run.get("execution_evidence") or {}).get("adapter")
                    != "knowbench/formal-instruction-host/v1"
                ):
                    raise Forbidden(
                        "Instruction registration requires private single-turn execution evidence"
                    )
            public_dependencies = None
            if isinstance(frozen.draft.definition.procedure, Orchestration):
                from app.application.workbench.formal_orchestration import (
                    resolve_owned_plan,
                )

                if frozen.validation.execution is None or (
                    run.get("execution_evidence") or {}
                ).get("adapter") not in (
                    "knowbench/formal-orchestration-host/v1",
                    "knowbench/formal-orchestration-tree-host/v1",
                ):
                    raise Forbidden(
                        "Formal experts require actual orchestration execution evidence"
                    )
                dependencies = await resolve_owned_plan(
                    self.repo,
                    self,
                    self.operations,
                    owner,
                    frozen.draft,
                    frozen.reference.method_id,
                    grants=grants,
                )
                if frozen.visibility == "public":
                    for dep in dependencies:
                        if dep.owner_subject != frozen.owner_subject:
                            raise Forbidden(
                                "Incubation permission does not grant public distribution"
                            )
                        await self.check_delivery_source(
                            owner, dep, internal_dependency=True
                        )
                    public_dependencies = {
                        (dep.reference.method_id, dep.reference.version): dep
                        for dep in dependencies
                    }
            if not await self._source(owner, frozen.owner_subject, frozen.draft.source):
                raise Forbidden("Source execution rights have not been verified")
            compilation = await self._compile(
                owner,
                frozen.reference.method_id,
                frozen.draft.definition,
                grants=grants,
                variant=frozen.draft.variant,
            )
            if set(compilation.dependencies) != set(frozen.validation.dependencies):
                raise Forbidden("Frozen dependencies differ from validation")
            if frozen.visibility == "public":
                # KnowMart independently qualifies listing and acquisition.
                await self.check_delivery_source(owner, frozen, run)
            await self.repo.insert_formal_method(
                {
                    "method_id": str(frozen.reference.method_id),
                    "version": frozen.reference.version,
                    "owner_actor_id": owner,
                    "caller": caller,
                    "digest": frozen.reference.digest,
                    "document": frozen.model_dump(mode="json", by_alias=True),
                    "run_id": str(frozen.validation.run_id),
                }
            )
            if public_dependencies is not None:
                # Reuse recursive admission while the new row is still uncommitted.
                from app.application.workbench.formal_method_catalog import (
                    FormalMethodCatalog,
                )

                await FormalMethodCatalog(
                    self.repo, self, self.operations
                ).resolve_owned_admission(
                    owner, frozen.reference, resolved=public_dependencies
                )
            return {
                "reference": frozen.reference.model_dump(mode="json"),
                "owner_subject": frozen.owner_subject,
                "status": "registered",
            }

    async def registration(
        self, subject: str, method_id: str, version: int, *, caller: str
    ):
        async with self.repo.transaction():
            owner = await self._owner(subject)
            row = await self.repo.formal_method(owner, method_id, version)
            if row is None or row["caller"] != caller:
                raise NotFound("Formal method registration not found")
            frozen = FrozenFormalMethod.model_validate(row["document"])
            return {
                "reference": frozen.reference.model_dump(mode="json"),
                "owner_subject": subject,
                "status": "registered",
            }
