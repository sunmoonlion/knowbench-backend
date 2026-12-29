"""Frozen dependency identity still gates the last source lookup."""

from uuid import UUID

import pytest
from program_control_fixture import empty_workshop, withdraw
from test_capabilities_db import body, service
from test_formal_script_execution_db import mixed_expert
from test_public_expert_db import reviewed_plan
from test_source_licenses import SourceLicenseCatalog, license_record
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db

from app.application.workbench import program_controls
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.program_controls import ProgramTarget
from app.infrastructure.workbench.repository import WorkbenchRepository


async def test_public_connector_uses_customer_account_but_requires_current_delivery_evidence(
    db,
):
    ctx, root, _ = await reviewed_plan(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        methods = ctx.factory(repo).formal_sources
        await methods.register(root, caller="knowlab")
        reg = methods.registry
        original = ctx.leaf.draft.source
        asset = await service(repo).library.create_connection(
            OTHER, body("buyer-account")
        )
        assert str(original.asset_id) != asset["id"]
        author = license_record(
            original.model_dump(), rights={"execute": True, "deliver": True}
        )
        buyer = license_record(
            original.model_dump(), record_id="other", subject="other"
        )
        methods.source_licenses = SourceLicenseCatalog((author, buyer))
        impl = original.model_copy(
            update={"asset_id": UUID(asset["id"]), "license_basis": buyer.basis}
        )
        assert await reg.leaf_source_authority(
            OTHER, "other", root.reference, ctx.leaf.reference, impl
        ) == (OTHER, "other", impl)
        with pytest.raises(WorkbenchError):
            await reg.leaf_source_authority(
                OTHER, "author", root.reference, ctx.leaf.reference, impl
            )
        for changed in (
            impl.model_copy(update={"entry": "something-else"}),
            impl.model_copy(update={"version": "999"}),
            impl.model_copy(update={"digest": "sha256:" + "e" * 64}),
        ):
            with pytest.raises(WorkbenchError):
                await reg.leaf_source_authority(
                    OTHER, "other", root.reference, ctx.leaf.reference, changed
                )
        with pytest.raises(WorkbenchError):
            await reg.leaf_source_authority(
                OTHER, "other", root.reference, ctx.leaf.reference, original
            )
        methods.business_reviews = tuple(
            r
            for r in methods.business_reviews
            if r.method_id != ctx.leaf.reference.method_id
        )
        with pytest.raises(WorkbenchError):
            await reg.leaf_source_authority(
                OTHER, "other", root.reference, ctx.leaf.reference, impl
            )


async def test_missing_or_different_root_cannot_promote_local_script(db):
    _, expert, leaves, factory, _ = await mixed_expert(db, "success", registered=True)
    script = next(f for f in leaves if f.draft.source.kind == "registered_script")
    async with db() as s:
        repo = WorkbenchRepository(s)
        registry = factory(repo).formal_sources.registry
        ref = script.reference
        source = script.draft.source
        assert await registry.leaf_source_authority(
            OWNER, "author", expert.reference, ref, source
        ) == (OWNER, "author", source)
        for root in (
            None,
            expert.reference.model_copy(update={"version": 99}),
            next(f.reference for f in leaves if f != script),
        ):
            with pytest.raises(WorkbenchError):
                await registry.leaf_source_authority(OWNER, "author", root, ref, source)
        with pytest.raises(WorkbenchError):
            await registry.leaf_source_authority(
                OTHER, "other", expert.reference, ref, source, temporary=True
            )
        with pytest.raises(WorkbenchError):
            await registry.leaf_source_authority(
                OWNER, "wrong", expert.reference, ref, source
            )
        async with repo.transaction():
            latest = next(
                r
                for r in await repo.direct_registrations(OWNER)
                if str(r["source_id"]) == source.source
            )
            await withdraw(
                repo, OWNER, source.source, latest["version"], latest["digest"]
            )
        assert str(latest["version"]) != source.version
        assert await registry.leaf_source_authority(
            OWNER, "author", expert.reference, ref, source
        ) == (OWNER, "author", source)
        bound = ProgramTarget(
            source_id=source.source, version=int(source.version), digest=source.digest
        )
        view = await program_controls.preview(
            repo, OWNER, bound, workshop=empty_workshop
        )
        assert view.impact.frozen == 1 and view.impact.guaranteed == 0
        await withdraw(repo, OWNER, source.source, int(source.version), source.digest)
        with pytest.raises(WorkbenchError):
            await registry.leaf_source_authority(
                OWNER, "author", expert.reference, ref, source
            )
