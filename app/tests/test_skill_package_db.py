"""Installed Skills are discovered lazily, with per-turn versions and revocation."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from skill_import_fixture import BASE, Example, decide_example, install_example
from test_capabilities_db import OTHER, OWNER, service
from test_capability_routes_db import application
from test_skill_package import archive
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from tool_invocation_support import (
    ObservedCapabilityTransport,
    read_skill,
    request_call,
)
from turn_model_fixture import platform_turn

from app.application.workbench import skill_imports
from app.domain.workbench.capabilities import (
    SelectionPut,
)
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.skill_installation import ArchiveInput, WrittenInput
from app.infrastructure.workbench.repository import WorkbenchRepository


def package(encoded=None):
    return Example(
        source=ArchiveInput(kind="zip", archive_base64=encoded or archive()),
        name="guidance",
        description="Design Agently workflows",
        version="commit-1",
    )


async def select_skill(svc, sid, skill):
    view = await svc.choices.selection(OWNER, sid)
    return await svc.choices.save_selection(
        OWNER,
        sid,
        SelectionPut(
            revision=view["revision"], skill_revisions={skill["id"]: skill["revision"]}
        ),
    )


def token(prepared):
    return prepared["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
        "Authorization"
    ].split()[1]


async def test_auto_discovery_late_install_lazy_reads_and_owner_isolation(
    db, monkeypatch
):
    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        assert (await svc.choices.selection(OWNER, sid))["skill_mode"] == "auto"
        request = package()
        page = await skill_imports.preview(svc, OWNER, request.preview())
        confirm = request.confirm(page)
        first = await skill_imports.install(svc, OWNER, request.preview_id, confirm)
        assert "resources" not in first["detail"] and len(first["detail"]["files"]) == 3
        assert (await skill_imports.install(svc, OWNER, request.preview_id, confirm))[
            "id"
        ] == first["id"]
        other = await install_example(svc, OTHER, package())
        assert (await svc.choices.selection(OWNER, sid))["skills"] == []
        assert not (await svc.turns.prepare(OWNER, sid))["config"][
            "mcp_servers.sunmoon_capabilities"
        ]["enabled"]
        _, _, sid = await seed(db, root="/home/u/research/second")
        assert (await svc.choices.selection(OWNER, sid))["skill_revisions"] == {
            first["id"]: first["revision"]
        }
        prepared = await svc.turns.prepare(OWNER, sid)
        assert "Design Agently workflows" in str(prepared["inputs"])
        assert "Read references/guide.md" not in str(prepared["inputs"])
        assert "REFERENCE_SENTINEL" not in str(prepared["inputs"])
        assert other["id"] not in str(prepared)
        assert set(
            prepared["config"]["mcp_servers.sunmoon_capabilities"]["enabled_tools"]
        ) == {"skill_read", "skill_files"}
        auth = token(prepared)
        reads = []
        load_file = repo.skill_file

        async def record(owner, asset_id, path):
            reads.append((owner, asset_id, path))
            return await load_file(owner, asset_id, path)

        monkeypatch.setattr(repo, "skill_file", record)
        listed = await read_skill(
            svc, sid, auth, {"skill_id": first["id"]}, listing=True
        )
        assert len(listed["files"]) == 3 and reads == []
        result = await read_skill(
            svc, sid, auth, {"skill_id": first["id"], "path": "references/guide.md"}
        )
        assert result["text"] == "REFERENCE_SENTINEL"
        with pytest.raises(Forbidden):
            await read_skill(
                svc, sid, auth, {"skill_id": other["id"], "path": "SKILL.md"}
            )
        assert reads == [(OWNER, first["id"], "references/guide.md")]
        late = await install_example(
            svc,
            OWNER,
            Example(
                source=WrittenInput(kind="written", content="LATE_BODY"),
                name="late",
                description="Newly installed",
                version="1",
            ),
        )
        with pytest.raises(Forbidden):
            await read_skill(
                svc, sid, auth, {"skill_id": late["id"], "path": "SKILL.md"}
            )
        new = await svc.turns.prepare(OWNER, sid)
        assert "Newly installed" not in str(new["inputs"]) and "LATE_BODY" not in str(
            new["inputs"]
        )
        with pytest.raises(Forbidden):
            await read_skill(
                svc, sid, auth, {"skill_id": first["id"], "path": "SKILL.md"}
            )
        with pytest.raises(Forbidden):
            await read_skill(
                svc, sid, token(new), {"skill_id": late["id"], "path": "SKILL.md"}
            )
        await select_skill(svc, sid, late)
        limited = await svc.turns.prepare(OWNER, sid)
        assert "Newly installed" in str(limited["inputs"]) and "LATE_BODY" not in str(
            limited["inputs"]
        )
        assert (
            await read_skill(
                svc, sid, token(limited), {"skill_id": late["id"], "path": "SKILL.md"}
            )
        )["text"] == "LATE_BODY"


async def test_revocation_expiry_recovery_and_explicit_scope(db):
    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        a = await install_example(svc, OWNER, package())
        await select_skill(svc, sid, a)
        auth = token(await svc.turns.prepare(OWNER, sid))
    # A new service/repository instance reconstructs the scope from PostgreSQL.
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        assert (
            await read_skill(svc, sid, auth, {"skill_id": a["id"], "path": "SKILL.md"})
        )["text"].startswith("Read")
        await decide_example(svc, OWNER, a["id"], "disable")
        with pytest.raises(Forbidden):
            await read_skill(svc, sid, auth, {"skill_id": a["id"], "path": "SKILL.md"})
        assert not (await svc.turns.prepare(OWNER, sid))["config"][
            "mcp_servers.sunmoon_capabilities"
        ]["enabled"]
        enabled = await decide_example(svc, OWNER, a["id"], "enable")
        assert not (await svc.turns.prepare(OWNER, sid))["config"][
            "mcp_servers.sunmoon_capabilities"
        ]["enabled"]
        await select_skill(svc, sid, enabled)
        p = await svc.turns.prepare(OWNER, sid)
        selected = await repo.capability_selection(OWNER, sid)
        expired = {
            **selected["runtime"],
            "expires_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
        }
        async with repo.transaction():
            await repo.capability_runtime(OWNER, sid, expired)
        with pytest.raises(Forbidden):
            await read_skill(
                svc, sid, token(p), {"skill_id": a["id"], "path": "SKILL.md"}
            )
        before = await svc.turns.prepare(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(revision=selected["revision"], skill_revisions={}),
        )
        with pytest.raises(Forbidden):
            await read_skill(
                svc, sid, token(before), {"skill_id": a["id"], "path": "SKILL.md"}
            )
        assert (await svc.turns.prepare(OWNER, sid))["config"][
            "mcp_servers.sunmoon_capabilities"
        ]["enabled"] is False


async def test_http_package_import_and_lazy_mcp_read(db):
    _, _, sid = await seed(db)
    app = application(db, None)
    async with AsyncClient(
        transport=ObservedCapabilityTransport(app, db), base_url="http://testserver"
    ) as http:
        example = package()
        page = await http.post(BASE, json=example.preview().model_dump(mode="json"))
        assert page.is_success, page.text
        response = await http.post(
            f"{BASE}/{example.preview_id}/confirm",
            json=example.confirm(page.json()).model_dump(mode="json"),
        )
        assert response.status_code == 201, response.text
        asset = response.json()
        assert {"resources", "content"}.isdisjoint(asset["detail"])
        assert (await http.get("/api/workbench/capabilities")).status_code == 404
        catalog = await http.get(
            "/api/workbench/method-skill-center/installations/skill",
            params={"asset_id": asset["id"], "revision": asset["revision"]},
        )
        assert catalog.is_success and "Read references/guide.md" not in catalog.text
        async with db() as s:
            await select_skill(service(WorkbenchRepository(s)), sid, asset)
        instructions_url = (
            f"/api/workbench/method-skill-center/skills/{asset['id']}/instructions"
        )
        preview = await http.get(instructions_url)
        assert preview.json() == "Read references/guide.md"
        assert "no-store" in preview.headers["Cache-Control"]
        async with db() as session:
            other = await install_example(
                service(WorkbenchRepository(session)), OTHER, package()
            )
        denied = await http.get(instructions_url.replace(asset["id"], other["id"]))
        assert denied.status_code == 404
        async with db() as s:
            prepared = await service(WorkbenchRepository(s)).turns.prepare(OWNER, sid)
        headers = {"Authorization": "Bearer " + token(prepared)}
        url = f"/api/mcp/capabilities/{sid}"
        tools = (
            await http.post(
                url, headers=headers, json={"id": 1, "method": "tools/list"}
            )
        ).json()["result"]["tools"]
        assert {t["name"] for t in tools} == {"skill_read", "skill_files"}
        for t in tools:
            assert t["annotations"]["readOnlyHint"] is True
        result = (
            await http.post(
                url,
                headers=headers,
                json={
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "skill_read",
                        "arguments": {
                            "skill_id": asset["id"],
                            "path": "references/guide.md",
                        },
                    },
                },
            )
        ).json()
        assert (
            json.loads(result["result"]["content"][0]["text"])["text"]
            == "REFERENCE_SENTINEL"
        )
        async with db() as session:
            from app.application.workbench.resource_history import detail, history
            from app.domain.workbench.resource_history import UsageFilters

            repo = WorkbenchRepository(session)
            [loaded] = (
                await history(
                    repo,
                    OWNER,
                    UsageFilters.model_validate(
                        dict(resource="skill", asset_id=asset["id"])
                    ),
                )
            ).items
            assert loaded.status == "read" and loaded.mode == "codex"
            row = await detail(repo, OWNER, loaded.record_id)
            assert row.turn_id and "REFERENCE_SENTINEL" not in row.model_dump_json()
        from skill_import_fixture import review_and_decide

        await review_and_decide(http, asset, "disable")
        assert (await http.get(instructions_url)).json() == "Read references/guide.md"
        await review_and_decide(http, asset, "remove")
        assert (await http.get(instructions_url)).status_code == 404
        bad = await http.post(
            BASE,
            json={
                "preview_id": str(example.preview_id),
                "source": {"kind": "zip", "archive_base64": "bad"},
            },
        )
        assert bad.status_code == 422 and "archive_base64" not in bad.text
        large = await http.post(
            BASE,
            content=b"x" * (3 * 1024 * 1024 + 1),
        )
        assert large.status_code == 413


async def test_skill_discovery_never_grants_tool_dependencies(db):
    _, _, sid = await seed(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        # No tool can be introduced by text in an archive.
        a = await install_example(svc, OWNER, package())
        await select_skill(svc, sid, a)
        p = await svc.turns.prepare(OWNER, sid)
        with pytest.raises(Forbidden):
            await request_call(svc, sid, token(p), "shell", {"command": "echo unsafe"})
        from app.domain.workbench.projects import ExecutionScene

        frozen = await svc.turns.prepare(OWNER, sid, scene=ExecutionScene.METHOD)
        assert (
            frozen["inputs"] == []
            and not frozen["config"]["mcp_servers.sunmoon_capabilities"]["enabled"]
        )
        with pytest.raises(Forbidden):
            await read_skill(
                svc, sid, token(p), {"skill_id": a["id"], "path": "SKILL.md"}
            )
        svc.runtime_url = ""
        excluded = await svc.turns.prepare(OWNER, sid)
        assert not excluded["config"]["mcp_servers.sunmoon_capabilities"]["enabled"]
        assert "excluded from this turn" in str(excluded["inputs"])


async def test_runner_reuses_mcp_subscription_and_refreshes_turn_scope(db):
    from test_workbench_runner_db import FakeAppServer, _started, wait_for

    from app.application.workbench.session_service import SessionService

    fake = FakeAppServer()
    await fake.start()
    try:
        runner, sandbox, sid, thread = await _started(db, fake)
        runner.capabilities = service
        async with db() as session:
            svc = service(WorkbenchRepository(session))
            skill = await install_example(svc, OWNER, package())
            await select_skill(svc, sid, skill)

        scopes = []
        for index in range(3):
            request_id = f"reuse-{index}"
            async with db() as session:
                repo = WorkbenchRepository(session)
                if index == 2:
                    await decide_example(service(repo), OWNER, skill["id"], "disable")
                await platform_turn(
                    SessionService(repo), sid, OWNER, "hello", request_id
                )
            assert await runner.run_once() == 1
            scope = runner.links[sandbox].capability_scopes[thread]

            async def completed(scope=scope):
                async with db() as session:
                    selected = await WorkbenchRepository(
                        session
                    ).capability_runtime_by_session(sid)
                    assert selected
                    runtime = selected["runtime"]
                    return (
                        runtime["scope_id"] == scope
                        and runtime["status"] == "completed"
                    )

            assert await wait_for(completed)
            scopes.append(scope)
            resumes = [
                r["params"] for r in fake.requests if r["method"] == "thread/resume"
            ]
            assert (
                len(resumes)
                == sum(r["method"] == "thread/unsubscribe" for r in fake.requests)
                == (1 if index < 2 else 2)
            )
            # A real user question can still ask for an operation after the Skill is disabled.
            config = resumes[-1]["config"]["mcp_servers.sunmoon_capabilities"]
            assert config["enabled"] is True
            assert set(config["enabled_tools"]) == (
                {"request_session_operation", "skill_files", "skill_read"}
                if index < 2
                else {"request_session_operation"}
            )
            async with db() as s:
                current = await WorkbenchRepository(s).capability_runtime_by_session(
                    sid
                )
                assert current and bool(current["runtime"]["packages"]) is (index < 2)
                assert not current["runtime"]["tools"]
        assert len(set(scopes)) == 3
    finally:
        await fake.close()


@pytest.mark.parametrize("listing", [False, True])
async def test_skill_read_cannot_follow_a_turn_change_while_waiting_for_lock(
    db, monkeypatch, listing
):
    import asyncio

    from tool_invocation_support import observe_capability_call

    _, _, sid = await seed(db)
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        skill = await install_example(svc, OWNER, package())
        await select_skill(svc, sid, skill)
        before = await svc.turns.prepare(OWNER, sid)
        gateway = token(before)
        args = {"skill_id": skill["id"]}
        if not listing:
            args["path"] = "references/guide.md"
        name = "skill_files" if listing else "skill_read"
        old = await observe_capability_call(svc, sid, name, args)
        waiting, resume = asyncio.Event(), asyncio.Event()
        lock = svc.scope.lock_turn

        async def pause(owner, session_id):
            waiting.set()
            await resume.wait()
            return await lock(owner, session_id)

        monkeypatch.setattr(svc.scope, "lock_turn", pause)
        pending = asyncio.create_task(
            svc.gateway.skill_resource(sid, gateway, args, meta=old, listing=listing)
        )
        try:
            await asyncio.wait_for(waiting.wait(), 5)
            async with db() as other:
                repo = WorkbenchRepository(other)
                other_svc = service(repo)
                async with repo.transaction():
                    await repo.capability_runtime_event(
                        sid,
                        before["scope_id"],
                        old["x-codex-turn-metadata"]["turn_id"],
                        started=False,
                    )
                replacement = await install_example(
                    other_svc,
                    OWNER,
                    Example(
                        source=WrittenInput(kind="written", content="SECOND_TURN_BODY"),
                        name="replacement",
                        version="1",
                        description="Second turn only",
                    ),
                )
                await other_svc.choices.save_selection(
                    OWNER,
                    sid,
                    SelectionPut(
                        revision=before["revision"],
                        skill_revisions={replacement["id"]: replacement["revision"]},
                    ),
                )
                after = await other_svc.turns.prepare(
                    OWNER, sid, previous_gateway=gateway
                )
                assert (
                    token(after) != gateway and after["scope_id"] != before["scope_id"]
                )
                with pytest.raises(Forbidden, match="authorization expired"):
                    await other_svc.gateway.runtime(sid, gateway)
                retired = await observe_capability_call(other_svc, sid, name, args)
                with pytest.raises(Forbidden, match="outside the selected scope"):
                    await other_svc.gateway.skill_resource(
                        sid, token(after), args, meta=retired, listing=listing
                    )
                current_args = {"skill_id": replacement["id"]}
                if not listing:
                    current_args["path"] = "SKILL.md"
                new = await observe_capability_call(other_svc, sid, name, current_args)
                resource = await other_svc.gateway.skill_resource(
                    sid, token(after), current_args, meta=new, listing=listing
                )
                assert (
                    resource["skill_id"] == replacement["id"]
                    if listing
                    else resource["text"] == "SECOND_TURN_BODY"
                )
        except BaseException:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            raise
        finally:
            resume.set()
        with pytest.raises(Forbidden, match="authorization expired"):
            await asyncio.wait_for(pending, 5)


async def test_delayed_runner_ack_cannot_bind_replacement_skill_scope(db):
    from test_workbench_runner_db import FakeAppServer, _started

    from app.domain.workbench.projects import ExecutionScene

    fake = FakeAppServer()
    await fake.start()
    try:
        runner, sandbox, sid, thread = await _started(db, fake)
        runner.capabilities = service
        link = runner.links[sandbox]
        async with db() as session:
            svc = service(WorkbenchRepository(session))
            skill = await install_example(svc, OWNER, package())
            await select_skill(svc, sid, skill)
        await link.prepare_capabilities(thread, scene=ExecutionScene.CONVERSATION)
        first = link.capability_scopes[thread]
        await link.prepare_capabilities(thread, scene=ExecutionScene.CONVERSATION)
        replacement = link.capability_scopes[thread]
        await link.record_capability_turn(thread, "late-ack", first)
        async with db() as session:
            repo = WorkbenchRepository(session)
            selected = await repo.capability_runtime_by_session(sid)
            assert selected
            current = selected["runtime"]
            assert (
                current["scope_id"] == replacement and current["status"] == "prepared"
            )
            assert "turn_id" not in current
        await link.record_capability_turn(thread, "replacement", replacement)
        async with db() as session:
            svc = service(WorkbenchRepository(session))
            current = (await svc.repo.capability_runtime_by_session(sid))["runtime"]
            assert (
                current["turn_id"] == "replacement" and current["status"] == "applied"
            )
            gateway = token({"config": link.capability_config[thread]})
            value = await read_skill(
                svc,
                sid,
                gateway,
                {"skill_id": skill["id"], "path": "references/guide.md"},
            )
            assert value["text"] == "REFERENCE_SENTINEL"
    finally:
        await fake.close()


async def test_file_insert_failure_and_concurrent_retry_are_atomic(db):
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    request = package()
    async with db() as session:
        page = await skill_imports.preview(
            service(WorkbenchRepository(session)), OWNER, request.preview()
        )

    async def install():
        async with db() as session:
            return await skill_imports.install(
                service(WorkbenchRepository(session)),
                OWNER,
                request.preview_id,
                request.confirm(page),
            )

    async with db() as session:
        await session.execute(
            text("""ALTER TABLE workbench_skill_files ADD CONSTRAINT injected
            CHECK (path <> 'references/guide.md')""")
        )
        await session.commit()
        with pytest.raises(IntegrityError, match="injected"):
            await install()
        assert (
            await session.execute(
                text("SELECT count(*) FROM workbench_capability_assets")
            )
        ).scalar_one() == 0
        assert (
            await session.execute(text("SELECT count(*) FROM workbench_skill_files"))
        ).scalar_one() == 0
        await session.execute(
            text("ALTER TABLE workbench_skill_files DROP CONSTRAINT injected")
        )
        await session.commit()
        # Retry the same package bytes and request id from two sessions.
        a, b = await asyncio.gather(install(), install())
        assert a == b
        stored = await WorkbenchRepository(session).skill_package_files(OWNER, a["id"])
        assert set(stored) == {f["path"] for f in a["detail"]["files"]}
