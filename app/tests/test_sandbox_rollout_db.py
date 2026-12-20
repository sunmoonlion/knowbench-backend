"""Queued work must stay on the original sandbox across a provisioning change."""

import asyncio

import pytest
from sqlalchemy import text
from test_dispatch_renewal_db import WaitingServer
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import (
    TOKEN,
    FakeAppServer,
    RedisPublisher,
    _close,
    _pump,
    build_runner,
)
from turn_model_fixture import default_choice, deployment_credential, platform_turn

from app.application.workbench.session_service import SessionService
from app.infrastructure.workbench.repository import WorkbenchRepository


async def install(repo, host, status):
    async with repo.transaction():
        return await repo.upsert_provisioned_sandbox(
            owner_actor_id=OWNER,
            app_server_url=f"ws://127.0.0.1:{host.port}",
            token_ref=f"inline:{TOKEN}",
            codex_version="0.170.0",
            relay_user="u-d03",
            model_credential_id=await deployment_credential(repo, OWNER),
            status=status,
        )


@pytest.mark.parametrize(
    "transition", ["starting", "ready", "unchanged", "deleted", "absent"]
)
async def test_live_channel_follows_only_the_ready_installation(db, transition):
    old, new = FakeAppServer(), FakeAppServer()
    await old.start()
    await new.start()
    runner = build_runner(db, publisher=RedisPublisher(None, "t"), runner_id="operator")
    try:
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            sb = await install(repo, old, "ready")
            initial = await repo.get_sandbox(sb)
            question, _ = await platform_turn(
                SessionService(repo), None, OWNER, "first", "first", first_kind="chat"
            )
            sid = str(question["id"])
        await _pump(runner, 3)
        link = runner.links[sb]
        assert link.client is not None
        assert link.client.connected and link.generation
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            thread = (await repo.get_session(sid))["thread_id"]
            new.disk.add(thread)
            _, pending = await platform_turn(
                SessionService(repo), sid, OWNER, "follow-up", "second"
            )
            old.requests.clear()
            if transition in {"absent", "deleted"}:
                async with repo.transaction():
                    await repo.set_sandbox_status(
                        sb, transition, revision=str(initial["provision_revision"])
                    )
            else:
                host = old if transition == "unchanged" else new
                assert (
                    await install(
                        repo, host, "starting" if transition == "starting" else "ready"
                    )
                    == sb
                )
                # The GET observed before the PUT cannot expire the new lease or reopen an old target.
                async with repo.transaction():
                    await repo.set_sandbox_status(
                        sb,
                        "ready" if transition == "starting" else "absent",
                        revision=str(initial["provision_revision"]),
                    )
        if transition not in {"ready", "unchanged"}:
            assert await runner.run_once() == 0
            assert not old.requests and not new.requests
            async with db() as conn:
                repo = WorkbenchRepository(conn)
                assert (await repo.get_sandbox(sb))["status"] == transition
                assert (
                    await conn.scalar(
                        text("select status from workbench_commands where id=:id"),
                        {"id": pending["command_id"]},
                    )
                    == "pending"
                )
                assert not await repo.sandbox_generation(sb, runner_id=runner.runner_id)
                if transition == "starting":
                    current = await repo.get_sandbox(sb)
                    async with repo.transaction():
                        await repo.set_sandbox_status(
                            sb,
                            "ready",
                            revision=str(current["provision_revision"]),
                            previous="starting",
                        )
                else:
                    assert await install(repo, new, "ready") == sb
        await _pump(runner, 3)
        if transition == "unchanged":
            assert link is runner.links[sb] and not new.requests
            assert [
                r["method"] for r in old.requests if r["method"] == "turn/start"
            ] == ["turn/start"]
        else:
            assert not old.requests
            assert link.generation != runner.links[sb].generation
            # Verify the resumed thread before rotating its authority, then
            # verify idle state again immediately before changing its tools.
            methods = {
                "thread/start",
                "thread/resume",
                "thread/read",
                "thread/unsubscribe",
                "turn/start",
            }
            assert [
                (r["method"], r["params"].get("threadId"))
                for r in new.requests
                if r["method"] in methods
            ] == [
                ("thread/resume", thread),
                ("thread/read", thread),
                ("thread/read", thread),
                ("thread/unsubscribe", thread),
                ("thread/resume", thread),
                ("turn/start", thread),
            ]
        async with db() as conn:
            events = await WorkbenchRepository(conn).list_events(session_id=sid)
            assert [
                e["payload"]["request_id"]
                for e in events
                if e["type"] == "turn/accepted"
            ] == ["first", "second"]
    finally:
        await _close(runner)
        await old.close()
        await new.close()


async def test_replacement_while_waiting_for_a_receipt_never_sends_a_second_question(
    db,
):
    old, new = WaitingServer(), FakeAppServer()
    await old.start()
    await new.start()
    runner = build_runner(db, publisher=RedisPublisher(None, "t"), runner_id="receipt")
    async with db() as conn:
        repo = WorkbenchRepository(conn)
        sb = await install(repo, old, "ready")
        service = SessionService(repo)
        original = await default_choice(service, OWNER, None, kind="chat")
        _, receipt = await service.accept_user_turn(
            None, OWNER, "first", "receipt", first_kind="chat", model_choice=original
        )
    batch = asyncio.create_task(runner.run_once())
    try:
        async with asyncio.timeout(7):
            await old.received.wait()
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            assert await install(repo, new, "ready") == sb
            assert not await repo.sandbox_generation(sb, runner_id=runner.runner_id)
        old.answer.set()
        assert await batch == 1
        await _pump(runner, 3)
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            _, replay = await SessionService(repo).accept_user_turn(
                None,
                OWNER,
                "first",
                "receipt",
                first_kind="chat",
                model_choice=original,
            )
            assert replay["command_id"] == receipt["command_id"] and replay["_replay"]
            assert (
                await conn.execute(
                    text("select dispatch_state from workbench_commands")
                )
            ).scalars().all() == ["check"]
        assert [r["method"] for r in old.requests].count("turn/start") == 1
        assert not any(
            m["method"] in {"thread/start", "turn/start"} for m in new.requests
        )
    finally:
        old.answer.set()
        await asyncio.gather(batch, return_exceptions=True)
        await runner._shutdown()
        await old.close()
        await new.close()
