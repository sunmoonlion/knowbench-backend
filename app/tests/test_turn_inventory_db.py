"""Same verified catalog, different message choices, costs and authority."""

import json
from uuid import uuid4

import pytest
from selection_fixture import selected_proofs
from test_capabilities_db import OPERATION, OWNER, URL, Remote, body, service
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from tool_invocation_support import observe_capability_call, request_call

from app.application.workbench.turn_inventory import InventoryWithheld
from app.application.workbench.turn_search import search
from app.domain.workbench.capabilities import SelectionPut, tool_key
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.message_resources import MessageResources
from app.domain.workbench.resource_context import (
    SEARCH,
    Allowance,
    Prompt,
    ResourceWindow,
)
from app.domain.workbench.tool_registry import ToolRegistration
from app.infrastructure.workbench.repository import WorkbenchRepository

WINDOW = ResourceWindow(
    provider="fixture",
    model="tiny",
    context_tokens=32000,
    reserved_tokens=12000,
    entries=5,
    declaration_bytes=16000,
)
PROMPT = Prompt("fixture", "tiny", 500)


def test_budget_never_uses_cumulative_spending_or_another_model_to_expand_it():
    usage = {
        "modelContextWindow": 50000,
        "last": {"totalTokens": 18000},
        "total": {"totalTokens": 88000},
    }
    assert Allowance.calculate((WINDOW,), PROMPT, usage).declaration_bytes == 1500
    assert Allowance.calculate((WINDOW,), PROMPT, None).declaration_bytes == 16000
    assert (
        Allowance.calculate(
            (WINDOW,), PROMPT, {**usage, "modelContextWindow": 20000}
        ).declaration_bytes
        == 0
    )
    assert (
        Allowance.calculate((WINDOW,), Prompt("other", "tiny", 500), None)
        == Allowance()
    )


async def catalog(repo, sid):
    remote = Remote()
    template = remote.tools[0]
    remote.tools = [dict(template, name=f"send_{index:02}") for index in range(100)]
    operations = tuple(
        OPERATION.model_copy(
            update={
                "tool_name": t["name"],
                "operation": t["name"],
                "capability_ref": t["name"],
                "descriptor_digest": ToolRegistration.discover(
                    "mcp", URL, t
                ).descriptor_digest,
            }
        )
        for t in remote.tools
    )
    svc = service(repo, remote, operations=operations)
    svc.resource_windows = (WINDOW,)
    asset = await svc.library.create_connection(OWNER, body())
    keys = [tool_key(asset["id"], t["name"]) for t in remote.tools]
    view = await svc.choices.selection(OWNER, sid)
    await svc.choices.save_selection(
        OWNER,
        sid,
        SelectionPut(
            revision=view["revision"],
            tool_proofs=selected_proofs(view, *keys[:12]),
            purpose="Notify",
        ),
    )
    return svc, keys, asset, remote


async def test_five_of_one_hundred_load_without_search_and_one_never_truncates(db):
    _, _, sid = await seed(db, kind="chat")
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc, keys, _, remote = await catalog(repo, sid)
        selected = await repo.capability_selection(OWNER, sid)
        for n in (1, 5, 6):
            choice = MessageResources(
                mode="only", revision=selected["revision"], refs=tuple(keys[:n])
            ).bind(selected)
            if n == 6:
                with pytest.raises(InventoryWithheld):
                    await svc.turns.prepare(OWNER, sid, binding=choice, prompt=PROMPT)
                continue
            await svc.turns.prepare(OWNER, sid, binding=choice, prompt=PROMPT)
            runtime = (await repo.capability_selection(OWNER, sid))["runtime"]
            assert set(runtime["tools"]) == set(keys[:n])
            assert not runtime["discovery"]
            assert 0 < runtime["load"]["bytes"] <= 16000
            if n == 1:
                with pytest.raises(InventoryWithheld):
                    await svc.turns.prepare(
                        OWNER,
                        sid,
                        binding=choice,
                        prompt=Prompt("fixture", "tiny", 19950),
                    )
        assert not remote.calls


async def test_discovery_pages_are_read_only_pinned_and_expire(db):
    _, _, sid = await seed(db, kind="chat")
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc, keys, asset, remote = await catalog(repo, sid)
        selected = await repo.capability_selection(OWNER, sid)
        choice = MessageResources(mode="session", revision=selected["revision"]).bind(
            selected
        )
        prepared = await svc.turns.prepare(OWNER, sid, binding=choice, prompt=PROMPT)
        cfg = prepared["config"]["mcp_servers.sunmoon_capabilities"]
        assert cfg["enabled_tools"] == [SEARCH]
        token = cfg["http_headers"]["Authorization"].split()[1]

        async def lookup(**args):
            meta = await observe_capability_call(
                svc, sid, SEARCH, args, call_id=str(uuid4())
            )
            return await search(svc, sid, token, args, meta)

        with pytest.raises(Forbidden):
            await request_call(svc, sid, token, keys[0], {"to": "nobody"})
        first = await lookup(query="send")
        assert first["matches"] == 12 and len(first["items"]) == 5
        assert "only-server-knows" not in json.dumps(first)
        assert asset["id"] not in json.dumps(first)
        assert first["next_cursor"]
        with pytest.raises(Forbidden):
            await lookup(query="other", cursor=first["next_cursor"])
        second = await lookup(query="send", cursor=first["next_cursor"])
        assert len({i["reference"] for r in [first, second] for i in r["items"]}) == 10
        assert (await lookup(query="send_99"))["matches"] == 0
        with pytest.raises(Forbidden):
            await lookup()
        assert not remote.calls


async def test_scope_change_invalidates_page_and_unselected_guide_is_unreadable(db):
    from skill_import_fixture import decide_example, install_example
    from test_skill_package_db import package
    from tool_invocation_support import read_skill

    _, _, sid = await seed(db, kind="chat")
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc, keys, _, remote = await catalog(repo, sid)
        skill = await install_example(svc, OWNER, package())
        view = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=view["revision"],
                skill_revisions={skill["id"]: skill["revision"]},
                tool_proofs=selected_proofs(view, *keys[:5]),
                purpose="Reading",
            ),
        )
        selected = await repo.capability_selection(OWNER, sid)
        result = await svc.turns.prepare(
            OWNER,
            sid,
            prompt=PROMPT,
            binding=MessageResources(
                mode="session", revision=selected["revision"]
            ).bind(selected),
        )
        config = result["config"]["mcp_servers.sunmoon_capabilities"]
        assert config["enabled_tools"] == [SEARCH]
        assert "guidance" not in str(result["inputs"])
        token = config["http_headers"]["Authorization"].split()[1]
        with pytest.raises(Forbidden):
            await read_skill(
                svc, sid, token, {"skill_id": skill["id"], "path": "SKILL.md"}
            )
        args = {"query": "guidance"}
        meta = await observe_capability_call(svc, sid, SEARCH, args)
        row = await search(svc, sid, token, args, meta)
        assert row["matches"] == 1 and row["items"][0]["kind"] == "skill"
        assert "REFERENCE_SENTINEL" not in str(row)
        await decide_example(svc, OWNER, skill["id"], "disable")
        with pytest.raises(Forbidden):
            await search(svc, sid, token, args, meta)
        assert not remote.calls


async def test_oversize_schema_never_discards_constraints_or_delegates_to_search(db):
    _, _, sid = await seed(db, kind="chat")
    async with db() as s:
        repo = WorkbenchRepository(s)
        remote = Remote()
        remote.tools[0]["inputSchema"]["properties"]["to"]["description"] = (
            "必填的机构账户及收件范围。" * 550
        )
        operation = OPERATION.model_copy(
            update={
                "descriptor_digest": ToolRegistration.discover(
                    "mcp", URL, remote.tools[0]
                ).descriptor_digest
            }
        )
        svc = service(repo, remote, operations=(operation,))
        asset = await svc.library.create_connection(OWNER, body())
        key = tool_key(asset["id"], "send")
        view = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=view["revision"],
                tool_proofs=selected_proofs(view, key),
                purpose="Send",
            ),
        )
        before = await repo.capability_selection(OWNER, sid)
        with pytest.raises(InventoryWithheld):
            await svc.turns.prepare(
                OWNER,
                sid,
                binding=MessageResources(
                    mode="session", revision=before["revision"]
                ).bind(before),
            )
        after = await repo.capability_selection(OWNER, sid)
        assert before["runtime"] == after["runtime"]
        assert not remote.calls
