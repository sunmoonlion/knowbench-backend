"""User approval, live resource bindings and input handoff use the real call ledger."""

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_capabilities_db import approval, service
from test_service_function_sources_db import material_read_revision
from test_skill_execution_db import setup
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from tool_invocation_support import request_call

from app.domain.workbench.capabilities import CapabilityError
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.service_functions import register_revision


class Materials:
    def __init__(self, material, ref):
        self.material = material
        self.scope = {"session": ref}
        self.page_chars = 60000
        self.allowed = True
        self.content = "经批准的正文" * 14000
        self.calls = []

    def function_ticket(
        self, subject, sandbox, call_id, revision_digest, arguments_digest
    ):
        assert subject == "script-reader" and sandbox
        return SimpleNamespace(token="synthetic-read-only")

    async def invoke_data_query(self, name, token, body):
        args = body["arguments"]
        assert name == "read_input" and token == "synthetic-read-only"
        assert self.scope.items() <= args.items() and args["scope"] == "run"
        assert ("run" in args) != ("session" in args)
        assert args["material_id"] == self.material and args["version_no"] == 1
        return {
            "call_id": body["call_id"],
            "digest": body["digest"],
            "output": await self.page(args),
        }

    async def page(self, args):
        assert args["existing_only"] == bool(self.calls)
        start = args["offset"]
        self.calls.append(start)
        if not self.allowed:
            raise CapabilityError("Resource access revoked")
        part = self.content[start : start + self.page_chars]
        return {
            "source": {
                "material_id": self.material,
                "version_no": 1,
                "reading": "text/3",
                "sha256": "12345678",
            },
            "offset": start,
            "text": part,
            "more": start + len(part) < len(self.content),
            "title": None,
            "published_on": None,
        }


@pytest.mark.parametrize(
    "change", ["none", "revoked", "replaced", "too_big", "lost_call", "unregistered"]
)
async def test_material_is_resolved_only_after_approval_and_rechecked_before_input(
    db, change
):
    sid, executor, _, key, token = await setup(db)
    kb_session, material = str(uuid4()), str(uuid4())
    data = Materials(material, kb_session)
    async with db() as session:
        await register_revision(session, material_read_revision())
    args = {
        "path": "scripts/calculate.py",
        "inputs": [
            {
                "kind": "material",
                "name": "report.txt",
                "material_id": material,
                "version_no": 1,
                "reading": "text/3",
            }
        ],
    }
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await session.execute(
                text("""INSERT INTO auth_user (id,issuer,subject,roles,scopes)
                VALUES (:id,'test','script-reader','[]','[]')"""),
                {"id": OWNER},
            )
            await repo.set_knowbase_session(
                sid, kb_session, datetime.now(UTC) + timedelta(minutes=10)
            )
        svc = service(repo)
        svc.script_executor = executor
        svc.script_material_source = (data, data)
        staged = await request_call(svc, sid, token, key, args)
        call = await repo.capability_call(OWNER, staged["call_id"])
        assert not data.calls
        original = data.content
        if change == "too_big":
            data.content = "界" * 180000

        original_prepare = executor.prepare

        async def prepare(owner, run, body):
            if change == "unregistered":
                async with repo.transaction():
                    await session.execute(
                        text(
                            "DELETE FROM workbench_registry_service_functions WHERE name='read_input'"
                        )
                    )
            if change == "revoked":
                data.allowed = False
            if change == "replaced":
                data.content = "替换后的正文"
            if change == "lost_call":
                await svc.delivery.cancel_script(OWNER, run)

            return await original_prepare(owner, run, body)

        executor.prepare = prepare
        receipt = await svc.actions.decide(OWNER, call["id"], approval(call))
        if change == "none":
            assert receipt["status"] == "dispatching"
            assert data.calls == [0, 60000, 0, 60000]
            assert len(executor.started) == 1
            (item,) = executor.started[0][2]["inputs"]
            assert (
                item["path"] == "report.txt"
                and base64.b64decode(item["data_base64"]).decode() == original
            )
            await svc.actions.decide(OWNER, call["id"], approval(call))
            assert len(executor.started) == 1
        else:
            assert receipt["status"] == "failed" and not executor.started
        events = [
            row["payload"]
            for row in await repo.list_events(session_id=sid, after_cursor=0, limit=500)
            if row["type"] == "capability/script_inputs_prepared"
        ]
        if change == "none":
            assert events == [
                {
                    "call_id": call["id"],
                    "subject_digest": call["digest"],
                    "files": [
                        {
                            "name": "report.txt",
                            "bytes": len(original.encode()),
                            "sha256": item["sha256"],
                        }
                    ],
                }
            ]
        else:
            assert events == []
        stored = await repo.capability_call(OWNER, call["id"])
        assert material in json.dumps(stored["detail"]["arguments"])
        assert "经批准的正文" not in str(stored) and "data_base64" not in str(stored)


@pytest.mark.parametrize("outcome", ["delivered", "cancelled", "unlisted"])
async def test_package_reads_only_a_completed_session_result(db, outcome):
    from selection_fixture import prepare_package_script
    from test_workbench_ledger_db import handover

    from app.application.workbench.ledger import Ledger
    from app.domain.workbench.ai_roles import NO_AI
    from app.domain.workbench.states import AttemptState, TaskState

    sid, executor, asset, key, _ = await setup(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        svc.script_executor = executor
        led = Ledger(repo)
        task_id = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await led.transition(task_id, TaskState.VALIDATING)
        await led.transition(task_id, TaskState.QUEUED)
        prev = (
            await led.open_attempt(
                task_id,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="summary",
                step_version="1",
            )
        )["attempt_id"]
        await led.attempt_transition(prev, AttemptState.RUNNING)
        async with repo.transaction():
            art = await repo.put_artifact(
                task_id=task_id,
                attempt_id=prev,
                name="summary",
                kind="step",
                content={"answer": 21, "private": "not selected"},
            )
            if outcome != "unlisted":
                pinned = {k: art[k] for k in ("name", "version", "id", "digest")}
                await repo.update_attempt(prev, output_artifacts=[pinned])
        await led.attempt_transition(prev, AttemptState.COMPLETED)
        await led.transition(
            task_id,
            TaskState.CANCELLED if outcome == "cancelled" else TaskState.SUCCEEDED,
        )
        prepared = await prepare_package_script(svc, OWNER, sid, asset)
        token = prepared["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        args = {
            "path": "scripts/calculate.py",
            "inputs": [
                {
                    "kind": "step_output",
                    "task_id": task_id,
                    "artifact": "summary",
                    "version": 1,
                    "field": "answer",
                    "name": "previous.json",
                }
            ],
        }
        staged = await request_call(svc, sid, token, key, args)
        call = await repo.capability_call(OWNER, staged["call_id"])
        receipt = await svc.actions.decide(OWNER, call["id"], approval(call))
        if outcome == "delivered":
            assert receipt["status"] == "dispatching"
            (delivered,) = executor.started[0][2]["inputs"]
            assert base64.b64decode(delivered["data_base64"]) == b"21"
        else:
            assert receipt["status"] == "failed" and not executor.started


async def test_obsolete_method_binding_cannot_read_script_inputs():
    from app.application.workbench.script_inputs import resolve_inputs

    with pytest.raises(CapabilityError, match="method cannot inherit"):
        await resolve_inputs(
            None, OWNER, {"detail": {"method": {"task_id": str(uuid4())}}}, None
        )


async def test_smaller_material_pages_use_character_offsets_and_return_complete_utf8():
    from app.application.workbench.script_inputs import material_text

    material = str(uuid4())
    provider = Materials(material, "session")
    provider.page_chars = 1024
    provider.content = "项🙂a" * 30000

    actual = await material_text(
        provider.page,
        SimpleNamespace(material_id=material, version_no=1, reading="text/3"),
    )
    assert actual == provider.content.encode()
    assert provider.calls == list(range(0, len(provider.content), provider.page_chars))
