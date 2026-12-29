"""One delivery receipt and one Skill edition across three independent execution scopes."""

from copy import deepcopy
from uuid import UUID

import pytest
from method_access_support import ACCESS
from operation_defaults_fixture import choose_defaults
from selection_fixture import selected_proofs
from skill_import_fixture import Example
from test_capabilities_db import OTHER, OWNER, URL, approval, service
from test_connector_approval_scopes_db import READ_POLICY, Records
from test_method_capabilities_db import setup_method
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from tool_invocation_support import read_skill, request_call

from app.application.workbench.ledger import Ledger
from app.application.workbench.resource_history import detail, history
from app.application.workbench.skill_use import FIELD
from app.domain.workbench.capabilities import CapabilityError, SelectionPut
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.resource_history import UsageFilters
from app.domain.workbench.skill_installation import WrittenInput
from app.domain.workbench.states import AttemptState
from app.infrastructure.workbench.repository import WorkbenchRepository

ORDER = "WEB72005"
PURPOSE = "核对订单签收回执"
GUIDE = "按订单号查询邮件中的签收回执。核对订单号和签收数量，缺项时不要猜测。"


async def receipt_scopes(db):
    access = deepcopy(ACCESS)
    access.update(
        operations=["read"],
        resources=[
            {"resource_kind": "connector", "resource_role": "record", "values": [ORDER]}
        ],
    )
    access["data_transfer"].update(argument_fields=["id"], purpose=PURPOSE)
    example = Example(
        source=WrittenInput(kind="written", content=GUIDE),
        name="receipt-check",
        description=PURPOSE,
        version="3",
        tool_requirements=[dict(url=URL, name=READ_POLICY.tool_name, purpose=PURPOSE)],
    )
    (
        expert,
        task,
        attempt,
        connection,
        skill,
        other,
        key,
        token,
        remote,
    ) = await setup_method(
        db, access=access, remote=Records(), operation=READ_POLICY, guide=example
    )
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(READ_POLICY,))
        await Ledger(svc.repo).attempt_transition(attempt, AttemptState.RUNNING)
        await choose_defaults(svc, OWNER, connection, work=[key])
    scopes = {}
    for scene in ("chat", "work"):
        _, _, sid = await seed(
            db, kind=scene, root="/home/u/research/" + scene, operations=(READ_POLICY,)
        )
        async with db() as s:
            svc = service(WorkbenchRepository(s), remote, operations=(READ_POLICY,))
            view = await svc.choices.selection(OWNER, sid)
            assert view["skill_mode"] == "auto"
            if scene == "chat":
                assert not view["tools"]
                view = await svc.choices.save_selection(
                    OWNER,
                    sid,
                    SelectionPut(
                        revision=view["revision"],
                        tool_proofs=selected_proofs(view, key),
                        purpose=PURPOSE,
                        skill_revisions={UUID(skill["id"]): skill["revision"]},
                    ),
                )
                assert view["skill_mode"] == "explicit"
                assert view["skills"] == [skill["id"]]
            else:
                assert set(view["skills"]) == {skill["id"], other["id"]}
            assert view["tools"] == [key]
            prepared = await svc.turns.prepare(OWNER, sid)
            config = prepared["config"]["mcp_servers.sunmoon_capabilities"]
            assert GUIDE not in str(prepared)
            scopes[scene] = (sid, config["http_headers"]["Authorization"].split()[1])
    scopes["expert"] = (expert, token)
    return scopes, task, attempt, skill, other, key, remote


async def test_receipt_usage_is_not_inherited_between_scenes(db):
    scopes, task, attempt, skill, other, key, remote = await receipt_scopes(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote, operations=(READ_POLICY,))

        async def items(owner=OWNER, **filters):
            return (
                await history(repo, owner, UsageFilters.model_validate(filters))
            ).items

        assert not await items()
        turns = set()
        for index, (scene, (sid, token)) in enumerate(scopes.items()):
            args = {"id": ORDER, FIELD: skill["id"]}
            entry = {"skill_id": skill["id"], "path": "SKILL.md"}
            if scene != "work":
                with pytest.raises(Forbidden):
                    await read_skill(
                        svc, sid, token, {**entry, "skill_id": other["id"]}
                    )
            await read_skill(svc, sid, token, {"skill_id": skill["id"]}, listing=True)
            assert not await items(scene=scene)
            with pytest.raises(Forbidden, match="complete"):
                await request_call(svc, sid, token, key, args, call_id="before-read")
            guide = await read_skill(svc, sid, token, entry)
            assert guide["text"] == GUIDE
            [need] = guide["connection_dependencies"]
            assert need["selected_tools"] == [key]
            [read] = await items(scene=scene)
            assert read.status == "read" and read.version == "3"
            request = await request_call(svc, sid, token, key, args)
            call = await repo.capability_call(OWNER, request["call_id"])
            assert call["status"] == "awaiting_approval"
            assert not await items(scene=scene, status="used")
            assert len(remote.calls) == index
            answer = approval(call).model_copy(update={"remember_read": True})
            if scene == "work":
                with pytest.raises(CapabilityError, match="once-only"):
                    await svc.actions.decide(OWNER, call["id"], answer)
                assert len(remote.calls) == index
                answer = approval(call)
            result = await svc.actions.decide(OWNER, call["id"], answer)
            assert result["status"] == "succeeded"
            assert remote.calls == [(READ_POLICY.tool_name, {"id": ORDER})] * (
                index + 1
            )
            [used] = await items(scene=scene, status="used")
            assert used.record_id == read.record_id
            assert str(used.asset_id) == skill["id"] and used.version == "3"
            [linked] = await items(skill_read_id=used.record_id)
            assert str(linked.record_id) == call["id"]
            source = await detail(repo, OWNER, used.record_id)
            action = await detail(repo, OWNER, linked.record_id)
            assert source.scene == action.scene == scene
            assert source.mode == action.mode == "codex"
            assert action.skill_read_id == source.record_id
            assert source.turn_id == action.turn_id and source.turn_id not in turns
            turns.add(source.turn_id)
            assert (
                source.task_id
                == action.task_id
                == (UUID(task) if scene == "expert" else None)
            )
            assert (
                source.attempt_id
                == action.attempt_id
                == (UUID(attempt) if scene == "expert" else None)
            )
            assert source.decision_id == action.decision_id
            assert bool(source.decision_id) == (scene == "expert")
            assert action.account == "office@example.test"
            assert not await items(OTHER, skill_read_id=used.record_id)
        assert len(await items()) == 6
        assert not await items(mode="direct")
