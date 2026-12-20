"""No source outside the approved excerpt, no second operation on reopen."""

import json
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from test_direct_registry_db import DRAFTS
from test_instruction_runner_db import drive, stack
from test_program_assistance_db import EXPLANATION, browser, prepare, reviewed
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db


async def expire(db):
    async with db.begin() as session:
        await session.execute(
            text("""
            UPDATE workbench_explanation_permissions
            SET granted_at=granted_at-interval '2 days',expires_at=expires_at-interval '2 days'
        """)
        )


@pytest.mark.parametrize("case", ["success", "withdraw", "expire", "invalid_output"])
async def test_complete_once(db, case):
    identifier = uuid4()
    cipher = Fernet(Fernet.generate_key())
    result = (
        {**EXPLANATION, "code": "pass"} if case == "invalid_output" else EXPLANATION
    )
    s = await stack(
        db,
        setup_case=prepare,
        deferred=True,
        cipher=cipher,
        action="explain",
        identifier=identifier,
        result=result,
    )
    s.driver.credential_cipher = cipher
    s.units.ready = True
    path = f"{DRAFTS}/{identifier}"
    url = path + "/assistance/explanation"
    async with browser(db) as c:
        saved = (await c.get(path)).json()
        check = dict(action="check", operation_id=None)
        status = (await c.post(url, json=check)).json()
        operation = status["operation_id"]
        if case == "withdraw":
            closed = await c.post(
                url, json=dict(action="withdraw", operation_id=operation)
            )
            assert closed.json()["status"] == "withdrawn"
        if case == "expire":
            await expire(db)
        await drive(s)
        current = (await c.post(url, json=check)).json()
        receipt = current["receipt"]
        assert receipt["operation_id"] == operation
        if case in ("withdraw", "expire"):
            assert not s.provider_requests and receipt["meter"] == "not_called"
            assert receipt["state"] == "failed"
        else:
            (request,) = s.provider_requests
            outgoing = json.dumps(request)
            assert (
                "count=24" in outgoing
                and "private above" not in outgoing
                and "private below" not in outgoing
            )
            assert receipt["meter"] == "measured"
            if case == "success":
                assert receipt["proposal"] == EXPLANATION
            else:
                assert receipt["state"] == "failed" and receipt["proposal"] is None
            assert (
                await c.post(url, json=dict(action="withdraw", operation_id=operation))
            ).json() == current
        again = await c.post(
            url,
            json=dict(
                action="complete",
                operation_id=operation,
                stamp=saved["stamp"],
                revision=1,
            ),
        )
        assert again.json() == current
        assert (await c.get(path)).json() == saved
        async with db() as session:
            assert (
                await session.scalar(text("SELECT count(*) FROM workbench_tasks")) == 1
            )
            assert not await session.scalar(
                text("SELECT count(*) FROM workbench_calls")
            )


@pytest.mark.parametrize("case", ["withdraw", "change", "expire", "scope", "sandbox"])
async def test_allow_does_not_release_or_carry_over(db, case):
    _, _, url, _, body, _ = await reviewed(
        db, cipher=Fernet(Fernet.generate_key()), action="explain", identifier=uuid4()
    )
    path = url.removesuffix("/assistance")
    permit = url + "/explanation"
    op = body["operation_id"]
    grant = dict(action="allow", approval=body)
    check = dict(action="check", operation_id=op)
    complete = dict(action="complete", operation_id=op, stamp=body["stamp"], revision=1)
    async with browser(db) as c:
        assert (
            await c.post(
                permit,
                json={
                    **grant,
                    "approval": {**body, "action": "revise", "requirements": "edit"},
                },
            )
        ).status_code == 422
        assert (
            await c.post(permit, json={**grant, "approval": {**body, "first_line": 1}})
        ).status_code == 409
        assert (await c.post(permit, json=grant)).json()["status"] == "allowed"
        assert (
            await c.post(
                permit,
                json={**grant, "approval": {**body, "operation_id": str(uuid4())}},
            )
        ).status_code == 409
        assert (
            await c.post(permit, json={**grant, "approval": {**body, "first_line": 1}})
        ).status_code == 409
        async with browser(db, OTHER) as other:
            for cmd in (check, grant, complete, {**check, "action": "withdraw"}):
                assert (await other.post(permit, json=cmd)).status_code == 404
        if case == "withdraw":
            revoke = {**check, "action": "withdraw"}
            assert (await c.post(permit, json=revoke)).json()["status"] == "withdrawn"
            assert (await c.post(permit, json=grant)).json()["status"] == "withdrawn"
            assert (await c.post(permit, json=complete)).json()["status"] == "withdrawn"
        if case == "change":
            row = (await c.get(path)).json()
            change = dict(
                revision=1,
                origin=None,
                fields={**row["fields"], "purpose": "保留作者填写"},
            )
            assert (await c.put(path, json=change)).status_code == 200
            assert (await c.post(permit, json=complete)).json()["status"] == "changed"
            assert (
                await c.post(permit, json={**check, "operation_id": None})
            ).json() is None
        if case == "expire":
            await expire(db)
            assert (await c.post(permit, json=complete)).json()["status"] == "expired"
        if case == "scope":
            assert (
                await c.post(permit, json={**complete, "stamp": "0" * 64})
            ).status_code == 409
            assert (
                await c.post(permit, json={**complete, "last_line": 3})
            ).status_code == 422
        if case == "sandbox":
            async with db.begin() as session:
                await session.execute(
                    text(
                        "UPDATE workbench_sandboxes SET provision_revision=gen_random_uuid() WHERE owner_actor_id=:owner"
                    ),
                    dict(owner=OWNER),
                )
            assert (await c.post(permit, json=complete)).status_code == 409
        assert (await c.get(url)).json() is None
        async with db() as session:
            assert not await session.scalar(
                text("SELECT count(*) FROM workbench_tasks")
            )
            assert "count=24" not in await session.scalar(
                text("SELECT offer::text FROM workbench_explanation_permissions")
            )
