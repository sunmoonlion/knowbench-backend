"""A receipt relates to an exact read, never to every selected or previously read Skill."""

from uuid import UUID

import pytest
from selection_fixture import selected_proofs
from skill_import_fixture import decide_example
from test_browser_operations_db import browser_connection
from test_capabilities_db import OTHER, OWNER, approval
from test_platform_skills_db import confirm
from test_workbench_ledger_db import db as db
from tool_invocation_support import read_skill, request_call

from app.application.workbench import skill_changes
from app.application.workbench.resource_history import detail, history
from app.application.workbench.skill_use import FIELD, input_schema, separate
from app.domain.workbench.capabilities import CapabilityError, SelectionPut, tool_key
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.resource_history import UsageFilters
from app.domain.workbench.skill_execution import public_call
from app.infrastructure.workbench.platform_skills import platform_catalog


@pytest.mark.parametrize(
    "mode", ["verified", "unrelated", "lost", "revoked", "reenabled"]
)
async def test_adoption_requires_the_same_version_full_read_intent_and_receipt(
    db, monkeypatch, mode
):
    async with browser_connection(db, monkeypatch) as (
        repo,
        svc,
        worker,
        installed,
        sid,
    ):
        svc.platform_skills = platform_catalog()
        web, desk = [
            await confirm(svc, svc.platform_skills[slug].offer)
            for slug in ("web-interaction", "desktop-interaction")
        ]
        key = tool_key(installed["id"], "lookup")
        selected = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selected["revision"],
                tool_proofs=selected_proofs(selected, key),
                purpose="Delivery",
                skill_revisions={UUID(a["id"]): a["revision"] for a in [web, desk]},
            ),
        )
        prepared = await svc.turns.prepare(OWNER, sid)
        token = prepared["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        current = await repo.capability_runtime_by_session(sid)
        assert current
        runtime = current["runtime"]
        spec = runtime["tools"][key]
        assert FIELD in input_schema(spec, runtime["packages"])["properties"]
        assert FIELD not in spec["tool"]["inputSchema"]["properties"]
        args = {"order": "ABC", FIELD: web["id"]}

        async def records(actor=OWNER, **kw):
            return (await history(repo, actor, UsageFilters.model_validate(kw))).items

        await read_skill(svc, sid, token, {"skill_id": web["id"]}, listing=True)
        assert not await records()
        with pytest.raises(Forbidden, match="complete"):
            await request_call(svc, sid, token, key, args, call_id="unread")
        entry = {"skill_id": web["id"], "path": "SKILL.md"}
        await read_skill(svc, sid, token, {**entry, "limit": 10})
        await read_skill(svc, sid, token, {**entry, "offset": 11})
        with pytest.raises(Forbidden, match="complete"):
            await request_call(svc, sid, token, key, args, call_id="gap")
        await read_skill(svc, sid, token, {**entry, "offset": 10, "limit": 1})
        await read_skill(svc, sid, token, {**entry, "skill_id": desk["id"]})
        with pytest.raises(Forbidden, match="apply"):
            await request_call(svc, sid, token, key, {**args, FIELD: desk["id"]})
        assert not await records(status="used")
        assert len(await records(status="read")) == 4
        if mode == "unrelated":
            args.pop(FIELD)
        requested = await request_call(svc, sid, token, key, args)
        call = await repo.capability_call(OWNER, requested["call_id"])
        assert call["detail"]["arguments"] == {"order": "ABC"}
        assert "skill_basis" not in public_call(call)["detail"]
        assert not await records(status="used")
        assert not worker.docs
        impact, _, _ = await skill_changes.preview(svc, OWNER, web["id"], "disable")
        assert [str(r.call_id) for r in impact.uses] == (
            [] if mode == "unrelated" else [call["id"]]
        )
        if mode in ("revoked", "reenabled"):
            await decide_example(svc, OWNER, web["id"], "disable")
            if mode == "reenabled":
                await decide_example(svc, OWNER, web["id"], "enable")
                view = await svc.choices.selection(OWNER, sid)
                assert {"ref": web["id"], "code": "revision_changed"} in view["issues"]
                assert view["tools"] == [key]
                assert all(issue["ref"] == web["id"] for issue in view["issues"])
            with pytest.raises(CapabilityError):
                await svc.actions.decide(OWNER, call["id"], approval(call))
            assert not worker.docs and not await records(status="used")
            return
        worker.loss = mode == "lost"
        result = await svc.actions.decide(OWNER, call["id"], approval(call))
        assert result["status"] == ("unknown" if worker.loss else "succeeded")
        observed = await detail(repo, OWNER, UUID(call["id"]))
        if mode == "unrelated":
            assert not observed.skill_read_id and not await records(status="used")
            return
        assert observed.skill_read_id
        [related] = await records(skill_read_id=observed.skill_read_id)
        assert related.record_id == observed.record_id
        assert not await records(OTHER, skill_read_id=observed.skill_read_id)
        used = await records(status="used")
        if worker.loss:
            assert not used
        else:
            [adopted] = used
            assert adopted.record_id == observed.skill_read_id
            assert str(adopted.asset_id) == web["id"]
            assert adopted.version == "1.0.0"
            assert adopted.amount is None
            assert len(await records(status="read")) == 3


@pytest.mark.parametrize("change", ["valid", "before", "after", "other_service"])
async def test_dependency_contract_is_checked_before_approval_and_dispatch(db, change):
    from skill_import_fixture import Example, install_example
    from sqlalchemy import text
    from test_capabilities_db import OPERATION, URL, Remote, body, service
    from test_workbench_ledger_db import seed

    from app.domain.workbench.skill_installation import WrittenInput
    from app.infrastructure.workbench.repository import WorkbenchRepository

    _, _, sid = await seed(db)
    async with db() as session:
        remote = Remote()
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        conn = await svc.library.create_connection(OWNER, body())
        key = tool_key(conn["id"], "send")
        skill = await install_example(
            svc,
            OWNER,
            Example(
                source=WrittenInput(
                    kind="written", content="整理各仓交付，按要求发出周报。"
                ),
                name="weekly",
                description="分仓周报",
                version="1",
                tool_requirements=[
                    dict(
                        url="https://other.example.test/mcp"
                        if change == "other_service"
                        else URL,
                        name="send",
                        purpose="按要求发送周报",
                        descriptor_digest="0" * 64
                        if change == "before"
                        else OPERATION.descriptor_digest,
                    )
                ],
            ),
        )
        selected = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selected["revision"],
                tool_proofs=selected_proofs(selected, key),
                purpose="Weekly",
                skill_revisions={UUID(skill["id"]): skill["revision"]},
            ),
        )
        prepared = await svc.turns.prepare(OWNER, sid)
        token = prepared["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        guide = await read_skill(
            svc, sid, token, {"skill_id": skill["id"], "path": "SKILL.md"}
        )
        [need] = guide["connection_dependencies"]
        args = {"to": "review@example.test", FIELD: skill["id"]}
        if change in ("before", "other_service"):
            assert not need["selected_tools"]
            with pytest.raises(Forbidden, match="differs"):
                await request_call(svc, sid, token, key, args)
            assert not remote.calls
            async with repo.transaction():
                assert not await session.scalar(
                    text(
                        "SELECT count(*) FROM workbench_calls WHERE session_id=:sid AND kind='tool'"
                    ),
                    {"sid": sid},
                )
            return
        assert need["selected_tools"] == [key]
        result = await request_call(svc, sid, token, key, args)
        call = await repo.capability_call(OWNER, result["call_id"])
        assert not remote.calls and FIELD not in call["detail"]["arguments"]
        if change == "valid":
            saved = await svc.actions.decide(OWNER, call["id"], approval(call))
            assert saved["status"] == "succeeded"
            [(_, _, operation, native)] = remote.calls
            assert operation == "send" and native == {"to": args["to"]}
            return
        # Simulate a lost contract pin in storage without changing the package revision.
        async with repo.transaction():
            await session.execute(
                text("""UPDATE workbench_capability_assets
                SET detail=jsonb_set(detail,'{tool_requirements,0,descriptor_digest}',to_jsonb(repeat('1',64)))
                WHERE id=:id"""),
                {"id": skill["id"]},
            )
        with pytest.raises(Forbidden, match="differs"):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        assert not remote.calls


def test_broker_never_repurposes_fields_or_open_provider_schemas():
    for schema in [
        {"type": "object", "properties": {}},
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {FIELD: {"type": "number"}},
        },
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
            "patternProperties": {".*": {}},
        },
    ]:
        assert input_schema({"tool": {"inputSchema": schema}}, {"a": {}}) is schema

        args = {FIELD: None}
        assert separate(
            {"tool": {"inputSchema": schema}}, {"packages": {"a": {}}}, args
        ) == (args, None)


def test_broker_rejects_null_without_turning_it_into_an_unattributed_call():
    spec = {
        "tool": {
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {},
            }
        }
    }
    runtime = {"packages": {"a": {}}}
    args = {"order": "ABC", FIELD: None}
    with pytest.raises(Forbidden, match="Do not pass a null"):
        separate(spec, runtime, args)
    assert args[FIELD] is None
    assert separate(spec, runtime, {"order": "ABC"}) == ({"order": "ABC"}, None)
