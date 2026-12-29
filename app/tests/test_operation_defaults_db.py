"""Two accounts may use one server. Preferences bind one native operation and one account."""

import asyncio
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from operation_defaults_fixture import choose_defaults
from test_capabilities_db import (
    OPERATION,
    OTHER,
    OWNER,
    TOOLS,
    URL,
    Remote,
    body,
    service,
)
from test_capability_routes_db import application, principal
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed

from app.application.workbench.mcp_refresh import refresh
from app.application.workbench.operation_defaults import inspect
from app.domain.workbench.capabilities import ConnectionRenew, tool_key
from app.domain.workbench.mcp_refresh import RefreshRequest
from app.domain.workbench.tool_registry import ToolRegistration
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user

ROOT = "/api/workbench/method-skill-center/connections/"


async def test_two_windows_two_accounts_replay_and_revocation(db, monkeypatch):
    from mcp_services_fixture import enable_identity

    await enable_identity(db, monkeypatch)
    remote = Remote()
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        first = await svc.library.create_connection(OWNER, body())
        second = await svc.library.create_connection(
            OWNER,
            body("second-account").model_copy(
                update={"account_label": "personal", "token": "other"}
            ),
        )
    app = application(db, remote)
    path = ROOT + first["id"] + "/defaults"
    key = tool_key(first["id"], "send")
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        view = (await http.get(path)).json()
        assert view["reason"] == "unset" and view["work"]["selected"] == []
        assert (
            await http.post(
                "/api/workbench/capabilities/" + first["id"] + "/actions",
                json={"revision": 1, "action": "default_on"},
            )
        ).status_code == 404
        command = dict(
            basis=view["basis"],
            revision=0,
            asset_revision=1,
            chat=[],
            work=[key],
            operation_id=str(uuid4()),
        )
        assert (
            await http.put(
                path, json={**command, "work": [tool_key(second["id"], "send")]}
            )
        ).status_code == 409
        other = {**command, "operation_id": str(uuid4())}
        responses = await asyncio.gather(
            http.put(path, json=command), http.put(path, json=other)
        )
        assert sorted(r.status_code for r in responses) == [200, 409]
        saved = next(r.json() for r in responses if r.is_success)
        payload = {**command, "operation_id": saved["operation_id"]}
        assert (await http.put(path, json=payload)).json() == saved
        assert (await http.put(path, json={**payload, "work": []})).status_code == 409
        assert (await http.get(path)).json()["work"]["selected"] == [key]
        assert (await http.get(ROOT + second["id"] + "/defaults")).json()["work"][
            "selected"
        ] == []
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await http.get(path)).status_code == 404
        assert (await http.put(path, json=command)).status_code == 404
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        for kind in ("work", "chat", "expert"):
            _, _, sid = await seed(
                db, kind=kind, root="/home/u/research/" + kind, operations=(OPERATION,)
            )
            r = (await http.get(f"/api/workbench/sessions/{sid}/capabilities")).json()
            assert r["tools"] == ([key] if kind == "work" else [])
        async with db() as s:
            svc = service(WorkbenchRepository(s), remote)
            await svc.library.renew(
                OWNER,
                first["id"],
                ConnectionRenew(operation_id=uuid4(), revision=1, token="replacement"),
            )
        assert (await http.put(path, json=payload)).json() == saved
        view = (await http.get(path)).json()
        assert (
            view["reason"] == "renewed"
            and not view["work"]["selected"]
            and view["revision"] == 2
        )
    assert not remote.calls


def reviewed(tool):
    return OPERATION.model_copy(
        update={
            "tool_name": tool["name"],
            "descriptor_digest": ToolRegistration.discover(
                "mcp", URL, tool
            ).descriptor_digest,
        }
    )


async def test_only_revised_policy_loses_default_and_needs_explicit_selection(db):
    from app.domain.workbench.operation_needs import MissingOperation, choices

    remote = Remote()
    remote.tools.append(dict(TOOLS[0], name="other"))
    original = tuple(reviewed(t) for t in remote.tools)
    changed = (original[0].model_copy(update={"version": "2"}), original[1])
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote, operations=original)
        asset = await svc.library.create_connection(OWNER, body())
        send, other = [tool_key(asset["id"], name) for name in ("send", "other")]
        await choose_defaults(svc, OWNER, asset, work=[send, other])
        _, _, sid = await seed(db, operations=original)
        before = await svc.choices.selection(OWNER, sid)
        assert before["tools"] == [send, other] and not before["issues"]
        updated = service(repo, remote, operations=changed)
        view = await updated.choices.selection(OWNER, sid)
        assert view["issues"] == [{"ref": send, "code": "operation_changed"}]
        prepared = await updated.turns.prepare(OWNER, sid)
        enabled = prepared["config"]["mcp_servers.sunmoon_capabilities"][
            "enabled_tools"
        ]
        assert other in enabled and send not in enabled
        saved = (await repo.capability_selection(OWNER, sid))["detail"]
        accounts = await repo.capability_assets(OWNER)
        services = await repo.personal_mcp_services(OWNER)
        need = MissingOperation(operation="send", reason="Test the original session")
        options, reason = choices(
            updated.operations, accounts, services, need, None, saved
        )
        assert not reason and {v.key: v.selected for v in options} == {
            send: False,
            other: True,
        }
        _, _, second = await seed(db, operations=changed, root="/home/u/research/new")
        future = await updated.choices.selection(OWNER, second)
        assert future["tools"] == [other]
        assert future["issues"] == [
            {"ref": asset["id"], "code": "default_operation_changed"}
        ]
        assert not remote.calls


async def test_limit_never_truncates_a_new_scope_and_policy_change_cannot_expand_it(db):
    remote = Remote()
    remote.tools = [dict(TOOLS[0], name="send_" + str(i)) for i in range(51)]
    operations = tuple(reviewed(tool) for tool in remote.tools)
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=operations)
        asset = await svc.library.create_connection(OWNER, body())
        initial, _, _ = await inspect(svc, OWNER, asset["id"])
        assert len(initial.options) == 51
        work = [op.key for op in initial.options[:50]]
        await choose_defaults(svc, OWNER, asset, work=work)
        second = await svc.library.create_connection(OWNER, body("another-account"))
        other, _, _ = await inspect(svc, OWNER, second["id"])
        assert other.work.remaining == 0 and other.chat.remaining == 50
        import pytest

        from app.domain.workbench.errors import StaleStateVersion

        with pytest.raises(StaleStateVersion):
            await choose_defaults(svc, OWNER, second, work=[other.options[0].key])
        await choose_defaults(svc, OWNER, second, work=[], chat=[other.options[0].key])
        _, _, sid = await seed(db, operations=operations)
        assert (await svc.choices.selection(OWNER, sid))["tools"] == work
        # Original key stays unchanged. A revised description has a different approval basis.
        remote.tools[0] = {
            **remote.tools[0],
            "description": "Send to a different destination",
        }
        remote.tools.append(dict(TOOLS[0], name="new_action"))
        await refresh(
            svc, OWNER, asset["id"], RefreshRequest(operation_id=uuid4(), revision=1)
        )
        changed = tuple(reviewed(tool) for tool in remote.tools)
        updated = service(svc.repo, remote, operations=changed)
        view, _, _ = await inspect(updated, OWNER, asset["id"])
        assert view.work.unavailable == ["send_0"] and len(view.work.selected) == 49
        _, _, new = await seed(db, operations=changed, root="/home/u/research/later")
        current = await updated.choices.selection(OWNER, new)
        assert current["tools"] == view.work.selected
        assert {"ref": asset["id"], "code": "default_operation_changed"} in current[
            "issues"
        ]
        assert (await updated.choices.selection(OWNER, sid))["tools"] == work
        assert not remote.calls


async def test_internal_answers_and_lab_runs_never_inherit_personal_defaults(db):
    env, sandbox, original = await seed(db, kind="work")
    async with db() as session:
        from test_workbench_ledger_db import FixtureOperations

        repo = FixtureOperations(session, (OPERATION,))
        svc = service(repo)
        asset = await svc.library.create_connection(OWNER, body())
        key = tool_key(asset["id"], "send")
        await choose_defaults(svc, OWNER, asset, chat=[key], work=[key])
        async with repo.transaction():
            project = (await repo.get_session(original))["project_id"]
            for origin, kind, expected in [
                ("direct_answer", "chat", [key]),
                ("service-answer", "chat", []),
                ("knowlab-test", "expert", []),
            ]:
                sid = await repo.create_session(
                    owner_actor_id=OWNER,
                    sandbox_id=sandbox,
                    project_id=project if kind == "expert" else None,
                    environment_id=env if kind == "expert" else None,
                    project_root="/home/u/research/proj" if kind == "expert" else None,
                    agent_target="knowbench.default",
                    origin=origin,
                    kind=kind,
                )
                record = await repo.capability_selection(OWNER, sid)
                assert record["detail"]["tools"] == expected
