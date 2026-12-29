import asyncio
import json
import os
from pathlib import Path

from connection_change_fixture import confirm
from httpx import ASGITransport, AsyncClient
from selection_fixture import selected_proofs
from skill_import_fixture import Example, install_example
from test_capabilities_db import URL, Remote, body, service
from test_capability_routes_db import application
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db
from tool_invocation_support import read_skill

from app.domain.workbench.capabilities import (
    SelectionPut,
    tool_key,
)
from app.domain.workbench.skill_installation import WrittenInput
from app.infrastructure.workbench.repository import WorkbenchRepository


async def test_install_before_connecting_then_bind_current_account_and_revoke(db):
    _, _, sid = await seed(db)
    async with db() as s:
        remote = Remote()
        svc = service(WorkbenchRepository(s), remote)
        skill = await install_example(
            svc,
            OWNER,
            Example(
                source=WrittenInput(kind="written", content="Review before sending"),
                name="notice",
                description="Send a notice",
                version="1",
                tool_requirements=[
                    {
                        "url": URL,
                        "name": "send",
                        "purpose": "Deliver a confirmed notice",
                    }
                ],
            ),
        )
        assert (
            await svc.library.installation(
                OWNER, "skill", skill["id"], skill["revision"]
            )
        )["asset"]["detail"]["dependency_status"][0]["status"] == "connection_required"
        assert await svc.repo.capability_assets(OTHER) == []
        assert not (await svc.choices.selection(OWNER, sid))["skills"]
        _, _, sid = await seed(db, root="/home/u/research/auto")
        # Auto discovery includes guidance without granting any connection tools.
        prepared = await svc.turns.prepare(OWNER, sid)
        assert (
            '"unresolved_connection_dependencies": 1' in prepared["inputs"][0]["text"]
        )
        assert "candidates" not in prepared["inputs"][0]["text"]
        token = prepared["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        resource = await read_skill(
            svc, sid, token, {"skill_id": skill["id"], "path": "SKILL.md"}
        )
        assert resource["connection_dependencies"][0]["status"] == "connection_required"
        assert resource["connection_dependencies"][0]["selected_tools"] == []
        assert (
            resource["connection_dependencies"][0]["purpose"]
            == "Deliver a confirmed notice"
        )
        assert resource["connection_dependencies"][0]["origin"] == "confirmed"
        selection = await svc.choices.selection(OWNER, sid)
        selection = await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selection["revision"],
                skill_revisions={skill["id"]: skill["revision"]},
            ),
        )
        assert selection["skill_mode"] == "explicit"
        assert selection["tools"] == [] and selection["issues"] == []
        await check_guide_only(svc, sid, skill, "connection_required")
        first = await svc.library.create_connection(
            OWNER, body("portable-first-account")
        )
        second = await svc.library.create_connection(
            OWNER, body("portable-second-account")
        )
        assert not (await svc.library.installation(OTHER, "skill", None, None))[
            "requirements"
        ]
        async with AsyncClient(
            transport=ASGITransport(application(db, svc.remote)),
            base_url="http://testserver",
        ) as http:
            response = await http.get(
                "/api/workbench/method-skill-center/installations/skill",
                params={"asset_id": skill["id"], "revision": skill["revision"]},
            )
            assert response.status_code == 200
            view = response.json()
            [option] = view["requirements"]
            assert option["url"] == URL and option["effect"] == "send"
            assert option["resource_fields"] == [{"role": "recipient", "path": ["to"]}]
            assert option["argument_fields"] == ["to"]
            assert not view["history"]["editions"][0]["scripts"]
            assert not remote.calls
            output = os.getenv("CAPABILITY_UI_OUT")
            if output:
                target = Path(output)
                await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
                response = await http.get(f"/api/workbench/sessions/{sid}/capabilities")
                assert response.status_code == 200
                for name, data in (
                    ("connector-installation", view),
                    ("connector-selection", response.json()),
                ):
                    await asyncio.to_thread(
                        (target / (name + ".json")).write_text,
                        json.dumps(data, ensure_ascii=False, indent=2),
                    )
        second_key = tool_key(second["id"], "send")
        selection = await svc.choices.selection(OWNER, sid)
        selected = await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selection["revision"],
                skill_revisions={skill["id"]: skill["revision"]},
                tool_proofs=selected_proofs(selection, second_key),
            ),
        )
        dependency = selected["available_skills"][0]["detail"]["dependency_status"][0]
        assert dependency["status"] == "selected" and len(dependency["candidates"]) == 2
        prepared = await svc.turns.prepare(OWNER, sid)
        enabled = prepared["config"]["mcp_servers.sunmoon_capabilities"][
            "enabled_tools"
        ]
        assert second_key in enabled and tool_key(first["id"], "send") not in enabled
        await confirm(svc, OWNER, second["id"], "pause", second["revision"])
        degraded = await check_guide_only(svc, sid, skill, "selection_required")
        assert "excluded from this turn" in degraded["inputs"][0]["text"]
        # Presence of the first account never makes it an implicit replacement.
        current = await svc.choices.selection(OWNER, sid)
        assert current["tools"] == [second_key]
        assert current["skills"] == [skill["id"]]
        assert {v["ref"] for v in current["issues"]} == {second_key}


async def check_guide_only(svc, sid, skill, status):
    prepared = await svc.turns.prepare(OWNER, sid)
    server = prepared["config"]["mcp_servers.sunmoon_capabilities"]
    assert server["enabled"]
    token = server["http_headers"]["Authorization"].split()[1]
    resource = await read_skill(
        svc, sid, token, {"skill_id": skill["id"], "path": "SKILL.md"}
    )
    (dependency,) = resource["connection_dependencies"]
    assert dependency["status"] == status
    assert dependency["selected_tools"] == []
    assert "candidates" not in dependency
    for asset in await svc.repo.capability_assets(OWNER):
        if asset["kind"] == "connection":
            assert tool_key(asset["id"], "send") not in server["enabled_tools"]
    assert not svc.remote.calls
    return prepared
