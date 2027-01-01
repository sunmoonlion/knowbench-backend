"""Resolve scene candidates from KnowBench registrations and intersect current grants."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from uuid import UUID

from app.application.workbench import platform_programs
from app.application.workbench.resource_catalog import (
    SourceCatalog,
    UnitRef,
    workshop_matches,
)
from app.domain.workbench.capabilities import (
    CapabilityError,
    require_open_protocol,
)
from app.domain.workbench.errors import Forbidden, NotFound
from app.domain.workbench.formal_method_admission_generated import (
    FormalMethodSource,
    FrozenFormalMethod,
    OperationInterface,
)
from app.domain.workbench.formal_method_generated import (
    CapabilityDeclaration,
    FormalMethodDefinition,
    MethodRef,
)
from app.domain.workbench.incubation_tools import CompositionGrants, TaskGrants
from app.domain.workbench.method_capabilities import (
    ProgramInterface,
    SampleComparison,
    SampleQuery,
)
from app.domain.workbench.method_search import positive_fields, search_terms
from app.domain.workbench.registry_sources import RegisteredSource, SourceRevision
from app.domain.workbench.resource_catalog import ResourcePlan
from app.domain.workbench.script_pricing import ScriptOperation

type Installation = tuple[FormalMethodSource, str, str | None]


def _catalog_source(src: FormalMethodSource) -> FormalMethodSource:
    if src.lookup:
        return src.model_copy(update={"asset_id": None, "asset_revision": None})
    return src


class SceneRegistry:
    def __init__(self, methods, repo):
        self.methods = methods
        self.repo = repo

    @property
    def market(self):
        return self.methods.market

    @staticmethod
    def direct_source(
        revision: RegisteredSource,
        *,
        basis: str = "owner",
        entry_key: str | None = None,
    ) -> FormalMethodSource:
        if revision.kind == "script":
            if revision.program_contract is None:
                raise CapabilityError("Registered program lacks a pinned contract")
            try:
                launch = revision.program_contract.resolve_entry(entry_key)
            except ValueError as exc:
                raise CapabilityError("Unavailable program entry") from exc
            entry = entry_key or launch.path
        else:
            entry = revision.name
        return FormalMethodSource(
            asset_id=None,
            asset_revision=None,
            kind="registered_" + revision.kind,
            source=str(revision.source_id),
            version=str(revision.version),
            digest=revision.digest,
            entry=entry,
            license_basis=basis,
        )

    def _require_matching_source(
        self, source: FormalMethodSource, revision: RegisteredSource
    ) -> None:
        if self.direct_source(revision, entry_key=source.entry) != source:
            raise CapabilityError(
                "Direct implementation differs from its registered revision"
            )

    async def check_direct_source(
        self, owner: str, source: FormalMethodSource
    ) -> RegisteredSource:
        metadata = await self.repo.source_metadata(
            owner, source.source, int(source.version), source.digest
        )
        self._require_matching_source(source, metadata)
        return metadata

    async def read_direct_source(
        self, owner: str, source: FormalMethodSource
    ) -> SourceRevision:
        row = await self.repo.direct_revision(
            owner, source.source, int(source.version), source.digest
        )
        revision = SourceRevision.from_row(row)
        self._require_matching_source(source, revision)
        return revision

    @staticmethod
    def registered_asset(
        source: FormalMethodSource, revision: RegisteredSource
    ) -> dict[str, Any]:
        return {
            "kind": source.kind,
            "id": str(revision.source_id),
            "revision": revision.version,
            "name": revision.name,
            "status": "active",
            "detail": {},
        }

    async def execution_asset(
        self, owner: str, source: FormalMethodSource
    ) -> dict[str, Any]:
        require_open_protocol(source.kind)
        if source.kind == "service_function":
            from app.domain.workbench.source_licenses import SourceIdentity

            pin = SourceIdentity(
                kind=source.kind,
                source=source.source,
                entry=source.entry,
                version=source.version,
                digest=source.digest,
            )
            rows = await self.repo.incubation_function_revisions([pin])
            if len(rows) != 1 or "step" not in rows[0].contract.scenes:
                raise CapabilityError(
                    "Function has no matching executable registration"
                )
            return {
                "kind": source.kind,
                "id": source.digest,
                "revision": int(source.version),
                "name": source.source + "/" + source.entry,
                "status": "active",
                "detail": {},
                "function": rows[0],
            }
        if source.is_registered:
            revision = await self.check_direct_source(owner, source)
            asset = self.registered_asset(source, revision)
            if source.kind == "registered_script":
                asset["program"] = revision
            return asset
        if source.asset_id is None:
            raise CapabilityError("This run has no selected installation")
        return await self.repo.capability_asset(owner, str(source.asset_id), lock=True)

    async def program_samples(
        self, subject: str, query: SampleQuery
    ) -> SampleComparison:
        from app.application.workbench import program_samples

        async with self.repo.transaction():
            owner = await self.methods._owner(subject)
            return await program_samples.review(self.repo, owner, query)

    async def program_interface(
        self,
        subject: str,
        source_id: UUID,
        version: int,
        source_digest: str,
        entry_key: str,
    ) -> ProgramInterface:
        async with self.repo.transaction():
            owner = await self.methods._owner(subject)
            edition = await platform_programs.resolve(
                self.methods,
                subject,
                source_id,
                version,
                source_digest,
                action="reference",
            )
            row = (
                edition.source
                if edition
                else await self.repo.source_metadata(
                    owner, source_id, version, source_digest
                )
            )
            contract = row.program_contract
            if row.kind != "script" or contract is None:
                raise NotFound("Unavailable program entry")
            if edition and edition.license.source.entry != entry_key:
                raise NotFound("Unavailable program entry")
            try:
                entry = contract.resolve_entry(entry_key)
            except ValueError as exc:
                raise NotFound("Unavailable program entry") from exc
            return ProgramInterface(
                caller_limit=contract.caller_limit,
                program_access=ScriptOperation.author_access(
                    self.methods.operations.script_tariff, contract
                ),
                **row.program_pin().model_dump(),
                name=row.name,
                purpose=contract.purpose,
                entry=entry_key,
                kind=entry.kind,
                python=contract.environment.version,
                dependencies=tuple(contract.environment.dependencies),
                input_schema=contract.input_schema,
                output_schema=contract.output_schema,
            )

    async def operation_interface(
        self, subject: str, reference: str
    ) -> OperationInterface:
        """Resolve the selected snapshot locally. Never open a connection for a preview."""
        from app.domain.workbench.tool_registry import connection_registration

        async with self.repo.transaction():
            owner = await self.methods._owner(subject)
            assets = await self.repo.capability_assets(owner)
            now = self.methods.now()
            for asset in assets:
                if asset["kind"] != "connection":
                    continue
                for src in self.methods._sources(asset, subject, now=now):
                    if src.kind != "mcp" or src.license_basis == "pending":
                        continue
                    src = _catalog_source(src)
                    if src.fingerprint() != reference:
                        continue
                    registration = connection_registration(asset, src.entry)
                    descriptor = registration.descriptor()
                    callers = []
                    for mode in ("host", "model"):
                        try:
                            self.methods.operations.formal_policy(
                                registration, caller=mode
                            )
                        except CapabilityError:
                            continue
                        callers.append(mode)
                    return OperationInterface.model_validate(
                        {
                            "source": src,
                            "input_schema": descriptor["inputSchema"],
                            "output_schema": descriptor.get("outputSchema"),
                            "callers": callers,
                        }
                    )
        raise NotFound("Operation unavailable")

    async def sources(self, subject: str, plan: ResourcePlan | None) -> SourceCatalog:
        async with self.repo.transaction():
            owner = await self.methods._owner(subject)
            assets = await self.repo.capability_assets(owner)
            now = self.methods.now()
            from app.application.workbench.operation_labels import account_labels
            from app.domain.workbench.capabilities import tool_key

            labels = await account_labels(self.repo, owner, assets)
            captions: dict[int, dict[str, str | bool]] = {}
            candidates: list[FormalMethodSource] = []
            lookups: dict[FormalMethodSource, int] = {}
            # Keep local installations until each is checked. A shared operation has one
            # catalog entry, but two accounts cannot supply parts of a single match.
            refs: dict[UnitRef, int] = {}
            for asset in assets:
                for src in self.methods._sources(asset, subject, now=now):
                    if src.lookup:
                        # Multiple accounts may offer one operation. An author
                        # selects its contract, never the executor's account.
                        src = _catalog_source(src)
                    if plan and src.kind in {"mcp", "skill_instruction"}:
                        kind = "mcp" if src.kind == "mcp" else "skill"
                        entry = src.entry if kind == "mcp" else "skill"
                        refs[kind, str(asset["id"]), asset["revision"], entry] = (
                            lookups.get(src, len(candidates))
                        )
                    if src.lookup:
                        if src in lookups:
                            continue
                        lookups[src] = len(candidates)
                    if src.kind in ("skill_instruction", "skill_script"):
                        detail = asset["detail"]
                        captions[len(candidates)] = {
                            "title": (detail.get("display_name") or asset["name"])[
                                :100
                            ],
                            "purpose": detail["description"][:280],
                            "category": "",
                        }
                    elif src.kind == "mcp":
                        caption = labels.get(tool_key(asset["id"], src.entry))
                        if (
                            caption
                            and caption.wording
                            and (not src.lookup or caption.audience == "public")
                        ):
                            captions[len(candidates)] = caption.wording.model_dump()
                    candidates.append(src)
            programs: list[tuple[RegisteredSource, bool, str, str | None]] = [
                (
                    RegisteredSource.model_validate(
                        {key: row[key] for key in RegisteredSource.model_fields}
                    ),
                    row["recommended"],
                    "owner",
                    None,
                )
                for row in await self.repo.program_options(owner)
            ]
            editions = await platform_programs.published(self.methods, subject)
            for edition in editions.values():
                if edition.license.program and edition.license.program.reference:
                    programs.append(
                        (
                            edition.source,
                            False,
                            edition.license.basis,
                            edition.license.source.entry,
                        )
                    )
            for revision, recommended, basis, licensed_entry in programs:
                contract = revision.program_contract
                if not contract:
                    continue
                for key in contract.entries():
                    if licensed_entry is not None and key != licensed_entry:
                        continue
                    source = self.direct_source(revision, basis=basis, entry_key=key)
                    if plan:
                        refs[
                            "program", str(revision.source_id), revision.version, key
                        ] = len(candidates)
                    captions[len(candidates)] = {
                        "title": revision.name[:100],
                        "purpose": contract.purpose[:280],
                        "recommended": recommended,
                        "category": "",
                    }
                    candidates.append(source)
            licenses = self.methods.source_licenses.incubation_functions(
                subject, now=now
            )
            if licenses:
                bases = {record.source.key(): record.basis for record in licenses}
                for revision in await self.repo.incubation_function_revisions(
                    [r.source for r in licenses]
                ):
                    key = (
                        "service_function",
                        revision.provider,
                        str(revision.version),
                        revision.digest,
                        revision.name,
                    )
                    candidates.append(
                        FormalMethodSource(
                            asset_id=None,
                            asset_revision=None,
                            kind="service_function",
                            source=revision.provider,
                            version=str(revision.version),
                            digest=revision.digest,
                            entry=revision.name,
                            license_basis=bases[key],
                        )
                    )
            matches = await workshop_matches(
                self.methods, owner, plan, editions.values(), refs
            )
            # Presentation accompanies this exact listing only, never a frozen source.
            return {
                "items": [src.model_dump(mode="json") for src in candidates],
                "specialty_matches": matches,
                "labels": [captions.get(i) for i in range(len(candidates))],
            }

    async def category_matches(self, subject, terms):
        from app.domain.workbench.errors import KnowbotUnavailable

        # Market facets are optional discovery metadata, never a use decision.
        lookup = getattr(self.market, "category_matches", None)
        if not terms or lookup is None:
            return []
        try:
            return await lookup(subject, terms)
        except KnowbotUnavailable:
            return []

    async def author_versions(
        self,
        subject,
        limit,
        offset,
        *,
        all_versions=False,
        declaration=None,
        goal=None,
        references=None,
    ):
        terms = search_terms(
            goal or "", *(positive_fields(declaration) if declaration else ())
        )
        topics = await self.category_matches(subject, terms) if goal else []
        owner = await self.repo.actor_for_subject(subject)
        if owner is None:
            return []
        return await self.repo.registry_method_candidates(
            owner,
            limit,
            offset,
            latest=not all_versions,
            host_only=bool(goal),
            eligible=[r.model_dump(mode="json") for r in references]
            if references is not None
            else None,
            terms=terms,
            topic_refs=topics,
            exclude_variants=references is None,
        )

    async def planning_versions(
        self,
        owner,
        limit,
        offset,
        *,
        query=None,
        locked=False,
        exclude_variants=False,
        include_variant_meta=False,
    ):
        terms = (
            search_terms(query.question, query.goal or "")
            if query and query.question
            else []
        )
        experts_only = bool(query and query.stage == "expert")
        hide_variants = bool(
            exclude_variants or (query and query.stage in ("directory", "composition"))
        )
        attach_modes = bool(not locked and query and query.stage == "directory")
        async with self.repo.transaction(independent=not locked):
            subject = await self.repo.subject_of_actor(owner)
            if not subject or self.market is None:
                raise CapabilityError("Formal method use qualification is unavailable")

        if not terms:
            # Browsing retains a bounded market window and its continuation.
            window = (100 // limit) * limit
            start = offset // window * window
            refs, more = await self.market.planning_window(subject, start, window)
            async with self.repo.transaction():
                rows = await self.repo.registry_method_candidates(
                    owner,
                    limit + 1,
                    offset - start,
                    public=True,
                    experts_only=experts_only,
                    eligible=[r.model_dump(mode="json") for r in refs],
                    exclude_variants=hide_variants,
                    include_variant_meta=include_variant_meta,
                )
            cursor = (
                offset + limit
                if len(rows) > limit
                else start + window
                if more
                else None
            )
            items = rows[:limit]
            if attach_modes:
                await self.attach_tool_intake_modes(owner, subject, items, public=True)
            return {"items": items, "next": cursor}

        topics = [] if experts_only else await self.category_matches(subject, terms)
        refs, more = await self.market.planning_window(subject, 0, 100)
        if more:
            # Exact-grant checks on indexed hits usually avoid shipping the full
            # grant set. Only authorized hits count toward the caller's page.
            hits = []
            index_offset = 0
            while len(hits) < offset + limit + 1:
                async with self.repo.transaction():
                    batch = await self.repo.registry_method_candidates(
                        owner,
                        100,
                        index_offset,
                        public=True,
                        experts_only=experts_only,
                        terms=terms,
                        topic_refs=topics,
                        matching=True,
                        exclude_variants=hide_variants,
                        include_variant_meta=include_variant_meta,
                    )
                if not batch:
                    break
                pins = [MethodRef.model_validate(self.reference(r)) for r in batch]
                allowed = await self.market.planning_formal_refs(
                    subject, [r.model_dump(mode="json") for r in pins]
                )
                hits.extend(
                    row for row, ref in zip(batch, pins, strict=True) if ref in allowed
                )
                if len(batch) < 100:
                    break
                index_offset += len(batch)
            if len(hits) > offset + limit:
                return {"items": hits[offset : offset + limit], "next": offset + limit}
            # Fill any remaining places from authorized non-hits. Advance the
            # market cursor only until this page is full, even if the directory
            # contains thousands of unrelated granted versions.
            result = hits[offset : offset + limit + 1]
            skip = max(offset - len(hits), 0)
            cursor = 0
            while True:
                async with self.repo.transaction():
                    extras = await self.repo.registry_method_candidates(
                        owner,
                        len(refs),
                        0,
                        terms=terms,
                        topic_refs=topics,
                        matching=False,
                        public=True,
                        experts_only=experts_only,
                        eligible=[r.model_dump(mode="json") for r in refs],
                        exclude_variants=hide_variants,
                        include_variant_meta=include_variant_meta,
                    )
                result.extend(extras[skip : skip + limit + 1 - len(result)])
                skip = max(0, skip - len(extras))
                if len(result) > limit or not more:
                    return {
                        "items": result[:limit],
                        "next": offset + limit if len(result) > limit else None,
                    }
                cursor += len(refs)
                refs, more = await self.market.planning_window(subject, cursor, 100)
        async with self.repo.transaction():
            rows = await self.repo.registry_method_candidates(
                owner,
                limit + 1,
                offset,
                public=True,
                experts_only=experts_only,
                terms=terms,
                topic_refs=topics,
                eligible=[r.model_dump(mode="json") for r in refs],
                exclude_variants=hide_variants,
                include_variant_meta=include_variant_meta,
            )
        return {
            "items": rows[:limit],
            "next": offset + limit if len(rows) > limit else None,
        }

    async def planning_definitions(
        self, owner, references, *, experts_only=False, locked=False
    ):
        """Exact consumer pins for one graph frontier; resolve market rights outside SQL."""
        requested = set(references)
        if not requested:
            return {}
        async with self.repo.transaction(independent=not locked):
            subject = await self.repo.subject_of_actor(owner)
        if not subject or self.market is None:
            raise CapabilityError("Formal method use qualification is unavailable")
        allowed = requested.intersection(
            await self.market.planning_formal_refs(
                subject, [r.model_dump(mode="json") for r in requested]
            )
        )
        return await self.local_definitions(owner, allowed, experts_only=experts_only)

    async def local_definitions(self, owner, allowed, *, experts_only=False):
        """Caller supplies exact pins that have already passed consumer authorization."""
        if not allowed:
            return {}
        async with self.repo.transaction():
            rows = await self.repo.registry_method_candidates(
                owner,
                len(allowed),
                0,
                public=True,
                experts_only=experts_only,
                definitions=True,
                identities_only=True,
                eligible=[r.model_dump(mode="json") for r in allowed],
            )
        result = {}
        for row in rows:
            ref = MethodRef.model_validate(self.reference(row))
            try:
                definition = FormalMethodDefinition.model_validate(row["definition"])
            except ValueError as exc:
                raise CapabilityError("Invalid registered method definition") from exc
            if ref not in allowed or definition.digest() != ref.digest:
                raise CapabilityError(
                    "Registered definition differs from its qualified version"
                )
            result[ref] = definition
        return result

    async def planning_definition(
        self, owner: str, reference: MethodRef, *, experts_only: bool = False
    ) -> FormalMethodDefinition:

        result = await self.planning_definitions(
            owner, [reference], experts_only=experts_only
        )
        if reference not in result:
            raise NotFound("No available method with this reference")
        return result[reference]

    async def planning_declaration(self, owner, reference, *, experts_only=False):
        definition = await self.planning_definition(
            owner, reference, experts_only=experts_only
        )
        return self.public_declaration(reference, definition)

    async def public_root_publisher(self, owner: str, root_ref: MethodRef):
        """Return (publisher_actor, root_frozen) if root_ref is a public registered method."""
        row = await self.repo.formal_method_by_pin(owner, root_ref, public=True)
        if row is None:
            return None
        frozen = FrozenFormalMethod.model_validate(row["document"])
        if frozen.reference != root_ref or frozen.visibility != "public":
            return None
        publisher = str(row["owner_actor_id"])
        if await self.repo.subject_of_actor(publisher) != frozen.owner_subject:
            raise CapabilityError("Published owner changed")
        return publisher, frozen

    async def closure_definitions(
        self,
        owner: str,
        root_ref: MethodRef,
        references,
        *,
        temporary: bool = False,
        prechecked_root: bool = False,
        local_only: bool = False,
        locked: bool = False,
    ):
        """Resolve consumer dependencies: public roots bind their publisher's verified closure."""
        from app.domain.workbench.errors import WorkbenchError

        requested = set(references)
        if not requested:
            return {}
        if temporary:
            return (
                await self.local_definitions(owner, requested)
                if local_only
                else await self.planning_definitions(owner, requested, locked=locked)
            )
        async with self.repo.transaction(independent=not locked):
            pub_info = await self.public_root_publisher(owner, root_ref)
        if pub_info is None:
            return (
                await self.local_definitions(owner, requested)
                if local_only
                else await self.planning_definitions(owner, requested, locked=locked)
            )
        if not prechecked_root and not local_only:
            root_ok = await self.planning_definitions(
                owner, [root_ref], experts_only=True, locked=locked
            )
            if root_ref not in root_ok:
                return {}
        publisher_actor, root_frozen = pub_info
        async with self.repo.transaction():
            requested = await self._reachable(publisher_actor, root_frozen, requested)
            rows = await self.repo.publisher_closure_methods(publisher_actor, requested)
            result = {}
            for row in rows:
                frozen = FrozenFormalMethod.model_validate(row["document"])
                if (
                    frozen.owner_subject != root_frozen.owner_subject
                    or frozen.reference not in requested
                    or frozen.draft.definition.digest() != frozen.reference.digest
                    or "host" not in frozen.draft.allowed_callers
                ):
                    continue
                try:
                    await self.methods.check_delivery_source(
                        publisher_actor,
                        frozen,
                        market=True,
                        internal_dependency=(frozen.reference != root_ref),
                    )
                except WorkbenchError:
                    continue
                result[frozen.reference] = frozen.draft.definition
            return result

    async def _reachable(self, publisher, root, requested):
        """Validation pins the immediate children of each subexpert, not a flattened graph."""
        reached = {root.reference}
        frontier = set(root.validation.dependencies)
        for _ in range(16):
            frontier -= reached
            if not frontier or len(reached) + len(frontier) > 1001:
                break
            reached.update(frontier)
            if requested <= reached:
                break
            rows = await self.repo.publisher_closure_methods(publisher, frontier)
            frontier = set()
            for row in rows:
                child = FrozenFormalMethod.model_validate(row["document"])
                if (
                    child.owner_subject == root.owner_subject
                    and "host" in child.draft.allowed_callers
                ):
                    frontier.update(child.validation.dependencies)
        return requested & reached

    async def leaf_source_authority(
        self,
        owner: str,
        subject: str | None,
        root_ref: MethodRef,
        leaf_ref: MethodRef,
        impl_or_source,
        *,
        temporary: bool = False,
    ) -> tuple[str, str, FormalMethodSource]:
        """Resolve one pinned provider. Account credentials always belong to the consumer."""
        from app.domain.workbench.errors import WorkbenchError

        if not root_ref or not leaf_ref or impl_or_source is None:
            raise CapabilityError("The approved implementation is missing")
        current = await self.repo.subject_of_actor(owner)
        if not current or (subject is not None and current != subject):
            raise CapabilityError("The consumer identity is unavailable")
        try:
            publisher = None
            root = None
            if not temporary:
                publisher, root = await self._implementation_pin(owner, root_ref)
                if not await self._reachable(publisher, root, set((leaf_ref,))):
                    raise CapabilityError(
                        "The approved plan does not include this method"
                    )
                if publisher != owner:
                    await self.methods.check_delivery_source(
                        publisher, root, market=True
                    )
            provider, leaf = await self._implementation_pin(
                publisher or owner, leaf_ref
            )
            original = leaf.draft.source
            if (
                not original
                or original.license_basis == "pending"
                or any(
                    getattr(original, k) != getattr(impl_or_source, k)
                    for k in ("kind", "source", "version", "entry", "digest")
                )
            ):
                raise CapabilityError("Frozen implementation changed")
            if (
                root
                and publisher != owner
                and (provider != publisher or root.owner_subject != leaf.owner_subject)
            ):
                raise CapabilityError("The approved provider changed")
            if provider != owner:
                await self.methods.check_delivery_source(
                    provider,
                    leaf,
                    market=True,
                    internal_dependency=bool(
                        root
                        and provider == publisher
                        and publisher != owner
                        and leaf_ref != root_ref
                    ),
                )
            elif current != leaf.owner_subject:
                raise CapabilityError("The approved owner changed")
            if original.kind in ("mcp", "a2a"):
                if not isinstance(
                    impl_or_source, FormalMethodSource
                ) or not await self.methods._source(owner, current, impl_or_source):
                    raise CapabilityError("A licensed consumer account is required")
                return owner, current, impl_or_source
            if (
                isinstance(impl_or_source, FormalMethodSource)
                and original != impl_or_source
            ):
                raise CapabilityError("The approved binding changed")
            if provider == owner and not await self.methods._source(
                provider, leaf.owner_subject, original
            ):
                raise CapabilityError("The approved source is unavailable")
            return provider, leaf.owner_subject, original
        except (ValueError, WorkbenchError) as exc:
            raise CapabilityError(
                "The approved implementation or delivery rights cannot be verified"
            ) from exc

    async def _implementation_pin(self, owner, ref):
        row = await self.repo.formal_method_by_pin(owner, ref, public=True)
        if row is None:
            raise CapabilityError("The exact method is unavailable")
        frozen = FrozenFormalMethod.model_validate(row["document"])
        provider = str(row["owner_actor_id"])
        if (
            frozen.reference != ref
            or "host" not in frozen.draft.allowed_callers
            or await self.repo.subject_of_actor(provider) != frozen.owner_subject
        ):
            raise CapabilityError("The provider or method reference changed")
        return provider, frozen

    async def attach_tool_intake_modes(
        self, owner: str, subject: str | None, rows: list[dict], *, public: bool = True
    ) -> list[dict]:
        """Attach eligible co-listed variant intake modes onto pure tool rows."""
        tool_refs = [
            MethodRef.model_validate(self.reference(r))
            for r in rows
            if r.get("method_kind") == "tool"
        ]
        if not tool_refs:
            return rows
        async with self.repo.transaction():
            vrows = await self.repo.variants_of_parent_refs(
                owner, tool_refs, public=public
            )
        if not vrows:
            return rows
        parsed: list[FrozenFormalMethod] = []
        for vrow in vrows:
            try:
                vf = FrozenFormalMethod.model_validate(vrow["document"])
            except ValueError:
                continue
            if (
                vf.draft.variant is None
                or vf.draft.definition.digest() != vf.reference.digest
            ):
                continue
            parsed.append(vf)
        if not parsed:
            return rows
        if public and self.market is not None and subject:
            allowed = await self.market.planning_formal_refs(
                subject, [vf.reference.model_dump(mode="json") for vf in parsed]
            )
            parsed = [vf for vf in parsed if vf.reference in allowed]
        by_parent: dict[MethodRef, list[FrozenFormalMethod]] = {}
        for vf in parsed:
            assert vf.draft.variant is not None
            by_parent.setdefault(vf.draft.variant.variant_of, []).append(vf)
        for group in by_parent.values():
            group.sort(
                key=lambda vf: (
                    0
                    if vf.draft.variant and vf.draft.variant.variant_kind == "direct"
                    else 1,
                    vf.draft.variant.label if vf.draft.variant else "",
                    str(vf.reference.method_id),
                    -vf.reference.version,
                )
            )
        for r in rows:
            if r.get("method_kind") != "tool":
                continue
            ref = MethodRef.model_validate(self.reference(r))
            group = by_parent.get(ref)
            if group:
                r["intake_modes"] = [
                    {
                        "variant_kind": vf.draft.variant.variant_kind,
                        "label": vf.draft.variant.label,
                        "reference": vf.reference.model_dump(mode="json"),
                        "public_inputs": sorted(
                            vf.draft.definition.interfaces()["inputs"].keys()
                        ),
                    }
                    for vf in group
                    if vf.draft.variant is not None
                ]
        return rows

    @staticmethod
    def public_declaration(reference, definition):
        outputs = {}
        for rule in definition.how_to_validate:
            outputs.setdefault(rule.promise_id, {}).update(dict.fromkeys(rule.outputs))
        return {
            "reference": reference.model_dump(mode="json"),
            "promise_outputs": {
                promise: list(names) for promise, names in outputs.items()
            },
            "declaration": definition.capability_declaration.model_dump(mode="json"),
        }

    @staticmethod
    def reference(row):
        return {
            "method_id": str(row["method_id"]),
            "version": row["latest_version"],
            "digest": row["digest"],
        }

    async def shared_grant(self, subject, reference):
        if not subject or self.market is None:
            return None
        page = await self.market.incubation_tools(subject, reference=reference)
        if page.subject == subject and len(page.items) == 1:
            grant = page.items[0]
            if grant.reference == reference:
                return grant
        return None

    async def _read_grants(
        self, subject: str | None, refs: Iterable[MethodRef]
    ) -> CompositionGrants:
        if not subject:
            return {}
        grants = {}
        for ref in refs:
            grant = await self.shared_grant(subject, ref)
            if grant is not None:
                grants[subject, ref] = grant
        return grants

    async def request_grants(self, subject, refs):
        """Resolve only non-owned pins of this request before the caller takes locks."""
        if not refs or self.market is None:
            return {}
        from app.domain.workbench.formal_method_generated import Orchestration

        # The admission contract pins the immediate children. An owned child
        # expert may depend on other authors' tools several levels below it.
        missing = []
        seen = set()
        pending = set(refs)
        depth = 0
        async with self.repo.transaction(independent=True):
            owner = await self.methods._owner(subject)
            while pending:
                depth += 1
                if depth > 16:
                    raise CapabilityError("Formal dependency depth limit")
                seen.update(pending)
                if len(seen) > 1000:
                    raise CapabilityError("Formal dependency closure limit")
                rows = await self.repo.registry_method_candidates(
                    owner,
                    len(pending),
                    0,
                    eligible=[ref.model_dump(mode="json") for ref in pending],
                    definitions=True,
                    identities_only=True,
                )
                children = set()
                for row in rows:
                    pending.remove(MethodRef.model_validate(self.reference(row)))
                    definition = FormalMethodDefinition.model_validate(
                        row["definition"]
                    )
                    if isinstance(definition.procedure, Orchestration):
                        for step in definition.procedure.steps:
                            children.update(step.candidates)
                missing.extend(pending)
                pending = children - seen
        return await self._read_grants(subject, missing)

    async def task_grants(
        self,
        task_id: str,
        *,
        owner: str | None = None,
        replay_attempt: str | None = None,
    ) -> TaskGrants:
        """Use only shared pins already bound to this exact execution snapshot."""
        from app.domain.workbench.formal_execution import snapshot_for_task

        if self.market is None:
            return {}
        async with self.repo.transaction(independent=True):
            task = await self.repo.get_task(task_id, owner_actor_id=owner)
            if task.get("pack_source") == "formal-expert":
                from app.domain.workbench.ordinary_expert import ConsumerPlan

                plan = ConsumerPlan.model_validate(task["pack_snapshot"])
                actor_id = str(task["owner_actor_id"])
                pub_info = (
                    None
                    if plan.temporary
                    else await self.public_root_publisher(actor_id, plan.reference)
                )
                if pub_info is not None:
                    refs = [plan.reference]
                else:
                    refs = [d.reference for d in plan.dependencies]
                    if not plan.temporary:
                        refs.append(plan.reference)
                subject = await self.repo.subject_of_actor(actor_id)
            else:
                refs = []
            if not refs and not (task.get("pack_snapshot") or {}).get("bindings"):
                return {}
            if not refs:
                if replay_attempt:
                    attempt = await self.repo.get_attempt(replay_attempt)
                    if str(attempt["task_id"]) == str(task_id) and (
                        attempt.get("refs") or {}
                    ).get("capability_call_id"):
                        return {}
                snapshot = snapshot_for_task(task)
                subject = await self.repo.subject_of_actor(str(task["owner_actor_id"]))
        if refs:
            if not subject:
                return {}
            eligible = await self.market.planning_formal_refs(
                subject, [r.model_dump(mode="json") for r in refs]
            )
            return frozenset(eligible)
        return await self._read_grants(
            subject, (binding.reference for binding in snapshot.bindings)
        )

    async def dependency(self, owner, reference, *, shared=True, grants=None):
        row = await self.repo.formal_method(
            owner, str(reference.method_id), reference.version
        )
        grant = None
        if row is None and shared and grants:
            subject = await self.repo.subject_of_actor(owner)
            grant = grants.get((subject, reference))
            if grant:
                publisher = await self.repo.actor_for_subject(grant.owner_subject)
                if publisher:
                    row = await self.repo.formal_method(
                        publisher, str(reference.method_id), reference.version
                    )
        if not row or row["caller"] != "knowlab" or row["digest"] != reference.digest:
            raise CapabilityError("Dependency has no accessible registration")
        frozen = FrozenFormalMethod.model_validate(row["document"])
        if frozen.reference != reference or (
            grant
            and (
                frozen.owner_subject != grant.owner_subject
                or frozen.visibility != "public"
                or frozen.draft.source is None
                or frozen.draft.source.kind not in ("mcp", "skill_script")
                or "host" not in frozen.draft.allowed_callers
            )
        ):
            raise CapabilityError("Dependency identity or host qualification changed")
        self.methods.require_supported_graph(frozen.draft)
        return frozen, grant

    async def binding_sources(
        self, owner: str, *, expected_subject: str | None = None
    ) -> list[Installation]:
        subject = await self.repo.subject_of_actor(owner)
        if not subject or (
            expected_subject is not None and expected_subject != subject
        ):
            raise Forbidden("The author account is unavailable")
        now = self.methods.now()
        return [
            (source, asset["name"], asset["detail"].get("account_label"))
            for asset in await self.repo.capability_assets(owner)
            for source in self.methods._sources(asset, subject, now=now)
            if source.license_basis != "pending" and source.asset_id is not None
        ]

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
        from app.application.workbench.formal_method_catalog import FormalMethodCatalog
        from app.domain.workbench.errors import WorkbenchError

        async with self.repo.transaction(independent=True):
            owner = await self.repo.actor_for_subject(subject)
        if owner is None:
            return {"items": [], "next": None}
        if self.market is None:
            raise CapabilityError("KnowMart incubation permissions are unavailable")
        if goal and (reference or after):
            raise CapabilityError(
                "A planning search starts from its own ranked directory"
            )
        terms = search_terms(
            goal or "", *(positive_fields(declaration) if declaration else ())
        )
        search = {"topic_terms": terms} if goal else {}
        page = await self.market.incubation_tools(
            subject,
            reference=reference,
            after=after,
            limit=100 if goal else limit,
            **search,
        )
        grants = list(page.items)
        market_truncated = False
        if goal:
            # This is a planning snapshot. Browse and exact reads continue using
            # the market cursor. Bound grant paging to at most 5 pages (500 grants).
            pages_fetched = 1
            while page.next and pages_fetched < 5:
                cursor = page.next
                page = await self.market.incubation_tools(
                    subject, after=str(cursor), limit=100, **search
                )
                if page.next and page.next <= cursor:
                    raise CapabilityError("Incubation directory cursor did not advance")
                grants.extend(page.items)
                pages_fetched += 1
            market_truncated = bool(page.next)
        # A pause, withdrawal or account change can commit while we wait for the
        # market. Read the buyer's installations once, after the last remote page.
        async with self.repo.transaction(independent=True):
            preloaded_sources = await self.binding_sources(
                owner, expected_subject=subject
            )
        if goal:
            installed_digests = {
                source.digest
                for source, _, _ in preloaded_sources
                if source.kind in ("mcp", "skill_script")
            }
            if not installed_digests:
                return {"items": [], "next": None, "partial": False}
            by_ref = {grant.reference: grant for grant in grants}
            async with self.repo.transaction():
                rows = await self.repo.registry_method_candidates(
                    owner,
                    len(by_ref),
                    0,
                    terms=terms,
                    public=True,
                    identities_only=True,
                    installed_digests=installed_digests,
                    eligible=[r.model_dump(mode="json") for r in by_ref],
                    topic_refs=[
                        r.model_dump(mode="json")
                        for r, g in by_ref.items()
                        if g.topic_hit
                    ],
                )
            grants = [by_ref[MethodRef.model_validate(self.reference(r))] for r in rows]
        ranked = []
        catalog = FormalMethodCatalog(self.repo, self.methods, self.methods.operations)
        for grant in grants:
            async with self.repo.transaction():
                try:
                    frozen = await catalog.shared_tool(grant)
                    options, selected = await self.methods.binding_options(
                        owner, frozen, preloaded_sources=preloaded_sources
                    )
                except (WorkbenchError, ValueError):
                    continue
                if not options or (goal and not selected):
                    continue
                item = {
                    "reference": frozen.reference.model_dump(mode="json"),
                    "scope": grant.scope,
                    "title": frozen.draft.definition.capability_declaration.title,
                }
                if reference:
                    item["definition"] = frozen.draft.definition.model_dump(
                        mode="json", by_alias=True
                    )
                if reference or goal or selected:
                    item["installations"] = [
                        {
                            "asset_id": str(key),
                            "revision": value.asset_revision,
                            "name": name,
                            "account": account,
                        }
                        for key, (value, name, account) in options.items()
                    ]
                    item["selected"] = str(selected) if selected else None
                score = 0
                if terms and not goal:
                    description = " ".join(
                        positive_fields(frozen.draft.definition.capability_declaration)
                    ).lower()
                    score = sum(term in description for term in terms)
                ranked.append((score, item))
                if goal and len(ranked) > limit:
                    break
        # Python sorting is stable when the global SQL ranking already applies.
        ranked.sort(key=lambda entry: entry[0], reverse=True)
        return {
            "items": [item for _, item in ranked[:limit]],
            **(
                {"partial": bool(market_truncated or len(ranked) > limit)}
                if goal
                else {}
            ),
            "next": str(page.next) if page.next else None,
        }
