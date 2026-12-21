"""A local lookup only vouches for a manifest. The later transfer has its own grant."""

import base64
import json
from contextlib import asynccontextmanager
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_capabilities_db import approval
from test_link_dispatch_db import SHIPMENTS, paired_call
from test_program_inbox_db import RAW
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db

from app.application.workbench import program_inbox as inbox
from app.application.workbench.link_control import control
from app.domain.workbench.capabilities import LinkControl, digest
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.program_inbox import OriginalDecision, PairedOriginalTarget
from app.infrastructure.workbench.agent_service_ws import WsAgentService


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("web", "staged"),
        ("desktop", "staged"),
        ("loss", "unknown"),
        ("replace", "failed"),
        ("short", "failed"),
        ("other", "failed"),
        ("malformed", "unknown"),
        ("revoke", "revoked"),
        ("discard", "discarded"),
        ("late", "revoked"),
        ("challenge", "failed"),
        ("refused", "failed"),
    ],
)
async def test_binding_and_handoff(db, monkeypatch, mode, expected):
    source = "manifest_web" if mode == "web" else "manifest_loss"
    async with paired_call(db, monkeypatch, source) as (svc, link, remote, call):
        cid = call["id"]
        args = (OWNER, call["session_id"], cid)
        result = await svc.decide(OWNER, cid, approval(call))
        if source == "manifest_loss":
            assert result["status"] == "unknown"
            with pytest.raises(WorkbenchError):
                await inbox.inspect(svc, *args)
            await control(
                svc,
                OWNER,
                cid,
                LinkControl(command="inspect", generation=1, control_revision=0),
            )
        offer = await inbox.inspect(svc, *args)
        assert isinstance(offer.target, PairedOriginalTarget)
        assert offer.target.file.model_dump() == SHIPMENTS
        assert str(offer.target.device_id) == link.request.device_id
        assert (
            offer.target.account == "User Seven"
            and "relay-owner" not in offer.model_dump_json()
        )
        choice = OriginalDecision(action="download", basis=offer.basis)
        discard = OriginalDecision(action="discard", basis=offer.basis)
        with pytest.raises(WorkbenchError):
            await inbox.decide(svc, str(uuid4()), *args[1:], choice)
        with pytest.raises(WorkbenchError):
            await inbox.decide(
                svc, *args, choice.model_copy(update={"basis": "b" * 64})
            )

        async def revoke():
            async with db.begin() as s:
                await s.execute(
                    text(
                        "UPDATE workbench_environments SET device_id=:device WHERE device_id=:old"
                    ),
                    dict(device=str(uuid4()), old=link.request.device_id),
                )

        frames = []
        challenge = str(uuid4())

        class Wire:
            async def send(self, data):
                frames.append(json.loads(data))

            async def recv(self):
                msg = frames[-1]
                response = dict(jsonrpc="2.0", id=msg["id"])
                ticket = dict(
                    challenge=challenge, transfer_digest=digest(frames[0]["params"])
                )
                if msg["method"] == "ui/selectOriginal":
                    assert len(frames) == 1
                    params = msg["params"]
                    assert (
                        params["file"] == SHIPMENTS and params["basis"] == offer.basis
                    )
                    assert params["workspace"] == str(offer.target.workspace)
                    assert params["receipt_digest"] == digest(link.result.model_dump())
                    assert (
                        await inbox.decide(svc, *args, choice)
                    ).status == "requesting"
                    if mode == "other":
                        ticket["transfer_digest"] = "a" * 64
                    if mode == "refused":
                        return json.dumps(dict(response, error={"code": -32014}))
                    if mode == "revoke":
                        await revoke()
                    if mode == "discard":
                        await inbox.decide(svc, *args, discard)
                    return json.dumps(dict(response, result=ticket))
                assert msg["method"] == "ui/releaseOriginal" and msg["params"] == ticket
                if mode == "loss":
                    raise TimeoutError
                if mode == "late":
                    await revoke()
                if mode == "challenge":
                    ticket["challenge"] = str(uuid4())
                content = (
                    RAW[:-1]
                    if mode == "short"
                    else (b"!" * len(RAW) if mode == "replace" else RAW)
                )
                ticket["content"] = base64.b64encode(content).decode("ascii")
                if mode == "malformed":
                    ticket["path"] = "unexpected"
                return json.dumps(dict(response, result=ticket))

        @asynccontextmanager
        async def stream(user):
            assert user == "relay-owner" and not frames
            yield Wire()

        service = WsAgentService("ws://unused", Mock())
        monkeypatch.setattr(service, "_stream", stream)
        svc.link_service = service
        receipt = await inbox.decide(svc, *args, choice)
        assert receipt.status == expected
        assert await inbox.inspect(svc, *args) == receipt
        assert await inbox.decide(svc, *args, choice) == receipt
        assert len(frames) == (
            1 if mode in ("other", "revoke", "discard", "refused") else 2
        )
        assert link.starts == 1 and not remote.calls
        async with db.begin() as s:
            sealed = await s.scalar(
                text("SELECT sealed FROM workbench_program_inbox WHERE call_id=:id"),
                dict(id=cid),
            )
        assert bool(sealed) == (expected == "staged")
        if expected == "staged":
            assert RAW not in bytes(sealed)
            assert (await inbox.available(svc, OWNER, None)).items == [receipt.pin()]
            if mode == "desktop":
                async with db.begin() as s:
                    await s.execute(
                        text(
                            "UPDATE workbench_environments SET status='offline' WHERE device_id=:device"
                        ),
                        dict(device=link.request.device_id),
                    )
                assert (await inbox.inspect(svc, *args)) == receipt
                async with db.begin() as s:
                    await s.execute(
                        text(
                            "UPDATE workbench_environments SET status='removed' WHERE device_id=:device"
                        ),
                        dict(device=link.request.device_id),
                    )
            else:
                await revoke()
            assert (await inbox.inspect(svc, *args)).status == "revoked"
            async with db.begin() as s:
                await s.execute(
                    text(
                        "UPDATE workbench_program_inbox SET checked_at=now()-interval '10 seconds' WHERE call_id=:id"
                    ),
                    dict(id=cid),
                )
            await inbox.cleanup(svc)
            assert (await inbox.inspect(svc, *args)).cleared_at
