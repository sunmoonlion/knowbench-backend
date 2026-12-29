"""Display text does not confer authority, publish private tools or mutate a binding."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_capabilities_db import OPERATION, OTHER, OWNER, TOOLS, Remote, body, service
from test_capability_routes_db import application, principal
from test_mcp_intake_db import role, run
from test_mcp_refresh_db import command
from test_public_operations_db import ROOT, SPEC, publish
from test_workbench_ledger_db import db as db

from app.application.errors.exceptions import AppException
from app.application.workbench.formal_methods import FormalMethods
from app.application.workbench.mcp_refresh import refresh
from app.application.workbench.operation_labels import account_labels
from app.application.workbench.public_operations import personal_page
from app.domain.workbench.capabilities import digest
from app.domain.workbench.operation_labels import PublicCorrection
from app.infrastructure.workbench import (
    mcp_deployments as deployment,
)
from app.infrastructure.workbench import (
    mcp_intake as intake,
)
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user

PRIVATE = dict(TOOLS[0], description="Private wording for this account")


def edit(tool):
    return dict(
        operation_id=str(uuid4()),
        name=tool["name"],
        descriptor_digest=digest(tool),
        revision=1,
        label_revision=0,
        wording=dict(title="查收据", purpose="查签收日期", category="邮件分组"),
    )


async def test_reviewer_cannot_promote_private_variant_or_edit_permissions(
    db, monkeypatch
):
    await publish(db, monkeypatch, TOOLS)
    settings = SimpleNamespace(
        workbench_mcp_services=(SPEC,),
        env=SPEC.environment,
    )
    reviewer = role(intake.REVIEW)

    async def desk(who=reviewer, **kw):
        return await run(
            db,
            deployment.reviewed_operations,
            who,
            settings,
            SPEC.service_id,
            revision=1,
            **kw,
        )

    for other in (role(intake.OPS), role(intake.MANAGER)):
        with pytest.raises(AppException) as denied:
            await desk(other)
        assert denied.value.status_code == 403
    page = await desk()
    basis = page["listing"]["digest"]
    [first] = page["items"]
    assert first["label"].audience == "public" and first["label"].source == "native"
    check = AsyncMock(return_value=reviewer)
    correction = PublicCorrection.model_validate(dict(edit(TOOLS[0]), basis=basis))
    for patch, who in [(edit(PRIVATE), reviewer), (edit(TOOLS[0]), role(intake.OPS))]:
        with pytest.raises(AppException):
            await desk(
                body=PublicCorrection.model_validate(dict(patch, basis=basis)),
                check_staff=AsyncMock(return_value=who),
            )
    saved = await desk(body=correction, check_staff=check)
    assert saved.source == "reviewer" and saved.revision == 1
    assert await desk(body=correction, check_staff=check) == saved
    with pytest.raises(AppException) as late:
        await desk(
            body=correction.model_copy(update={"operation_id": uuid4()}),
            check_staff=check,
        )
    assert late.value.status_code == 409
    for term in ["查收据", "邮件分组", "签收", "send"]:
        [row] = (await desk(q=term))["items"]
        assert row == dict(first, label=saved)
    assert not (await desk(q="Private wording"))["items"]
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        public = await personal_page(
            service(repo, operations=repo.default_catalog),
            OWNER,
            SPEC.service_id,
            1,
            basis,
            "查收据",
            0,
        )
        assert first.pop("proposal") is None
        assert public["items"] == [dict(first, label=saved)]
        same = await svc.library.create_connection(OWNER, body())
        labels = await account_labels(repo, OWNER, [same])
        assert list(labels.values()) == [saved]
        await s.execute(
            text(
                "INSERT INTO auth_user(id,issuer,subject,roles,scopes) VALUES (:o,'test','author','[]','[]')"
            ),
            dict(o=OWNER),
        )
        sources = await FormalMethods(repo, operations=(OPERATION,)).sources("author")
        assert sources["labels"] == [correction.wording.model_dump()]
        assert "查收据" not in str(sources["items"])
        assert await s.scalar(text("SELECT count(*) FROM workbench_mcp_labels")) == 1


async def test_private_corrections_stay_with_the_original_definition_and_account(
    db, monkeypatch
):
    await publish(db, monkeypatch, TOOLS)
    remote = Remote()
    remote.tools = [PRIVATE]
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        first = await svc.library.create_connection(OWNER, body())
        second = await svc.library.create_connection(OWNER, body("other-account"))
    async with db.begin() as s:
        # Two accounts retain one exact native contract. Recreate a pre-registration asset.
        result = await s.execute(
            text(
                "DELETE FROM workbench_mcp_contracts WHERE descriptor_digest=:proof RETURNING native_name"
            ),
            dict(proof=digest(PRIVATE)),
        )
        assert result.scalars().all() == ["send"]
    app = application(db, remote)
    path = f"{ROOT}/connections/{first['id']}/operations/labels"
    patch = edit(PRIVATE)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:

        async def save(data):
            return await http.post(path, json=data)

        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await save(patch)).status_code == 404
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        assert (await save(dict(patch, effect="read"))).status_code == 422
        wrong = await save(edit(TOOLS[0]))
        assert wrong.status_code == 409
        saved = await save(patch)
        assert saved.status_code == 200, saved.text
        assert saved.json()["source"] == "owner"
        assert (await save(patch)).json() == saved.json()
        assert (
            await save(
                dict(
                    patch,
                    wording=dict(
                        title="换名", purpose="查签收日期", category="邮件分组"
                    ),
                )
            )
        ).status_code == 409
        assert (await save(edit(PRIVATE))).status_code == 409
        async with db() as s:
            repo = WorkbenchRepository(s)
            svc = service(repo, remote)
            assert (
                await svc.library.installation(OWNER, "connection", first["id"], 1)
            )["asset"] == first
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_mcp_labels")) == 1
            )
            await refresh(svc, OWNER, first["id"], command())
            assets = await repo.capability_assets(OWNER)
            labels = await account_labels(repo, OWNER, assets)
            assert labels[first["detail"]["tools"][0]["key"]].source == "owner"
            assert labels[second["detail"]["tools"][0]["key"]].source == "native"
            assert not await account_labels(repo, OTHER, assets)
            current = await repo.capability_asset(OWNER, first["id"])
            remote.tools = [dict(PRIVATE, description="Changed")]
            await refresh(svc, OWNER, first["id"], command(current["revision"]))
            assets = await repo.capability_assets(OWNER)
            assert all(
                label.source == "native"
                for label in (await account_labels(repo, OWNER, assets)).values()
            )
        assert (await save(patch)).status_code == 409
    assert not remote.calls
