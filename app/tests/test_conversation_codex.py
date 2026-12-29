"""Opt-in real Codex. Model replies are synthetic and never leave the container."""

import asyncio
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import db as db
from test_workbench_routes import A, B
from test_workbench_routes import make_client as make_client
from turn_model_fixture import deployment_credential, turn_preview

from app.bootstrap.workbench import build_runner
from app.infrastructure.workbench.app_server_client import AppServerClient
from app.infrastructure.workbench.publisher import RedisPublisher
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import workbench_routes as routes

PROBES = Path(__file__).resolve().parents[1] / "scripts" / "probes"
ENDPOINT = "/api/workbench/turn-requests"


async def forward(reader, writer):
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    finally:
        writer.close()


@asynccontextmanager
async def sandbox(marker: str = "first", expected: int = 1):
    proc = await asyncio.create_subprocess_exec(
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "-i",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--tmpfs",
        "/tmp:exec",
        "-e",
        "HOME=/tmp",
        "-e",
        "SANDBOX_MARKER=" + marker,
        "-e",
        "CODEX_HOME=/tmp/conversation",
        "-v",
        f"{PROBES}:/probe:ro",
        "--entrypoint",
        "python3",
        os.getenv("CODEX_INSTRUCTION_TEST_IMAGE", "luna-local/sandbox:codex-0.170.0"),
        "/probe/codex_conversation.py",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    consumed = False

    async def bridge(reader, writer):
        nonlocal consumed
        if consumed:
            writer.close()
            return
        consumed = True
        await asyncio.gather(
            forward(reader, proc.stdin),
            forward(proc.stdout, writer),
            return_exceptions=True,
        )

    errors = asyncio.create_task(proc.stderr.read())
    try:
        async with asyncio.timeout(20):
            if await proc.stdout.readline() != b"ready\n":
                raise AssertionError((await errors).decode(errors="replace")[-680:])
        async with await asyncio.start_server(bridge, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            yield f"ws://127.0.0.1:{port}"
    finally:
        proc.stdin.close()
        async with asyncio.timeout(15):
            await proc.wait()
            result = await errors
    assert proc.returncode == 0
    assert re.findall(rb"^requests=(\d+)$", result, re.M) == [str(expected).encode()]


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_CODEX_INSTRUCTION_PROBE") != "1",
    reason="requires pinned local Codex",
)


@pytest.mark.parametrize("late_reply", [False, True])
async def test_real_codex_chat_recognizes_duplicate_first_question(
    db, make_client, monkeypatch, late_reply
):
    monkeypatch.setattr(routes, "ensure_data_session", AsyncMock())
    monkeypatch.setattr(routes, "publish_commands_wakeup", AsyncMock())
    monkeypatch.setattr(routes, "knowbase_v2", lambda: None)
    rid = str(uuid4())
    body: dict[str, object] = dict(
        request_id=rid, kind="chat", text="Reply with the isolated probe result."
    )
    runner = build_runner(
        db, publisher=RedisPublisher(None, "t"), runner_id="codex-conversation"
    )
    if late_reply:
        # Hold the actual native reply at the dispatcher boundary. Allow all
        # other notifications from the same connection to continue arriving.
        original = AppServerClient.request

        async def delay(client, method, *args, **kwargs):
            result = await original(client, method, *args, **kwargs)
            if method == "turn/start":
                await asyncio.sleep(runner.lease_ttl_seconds + 0.25)
            return result

        monkeypatch.setattr(AppServerClient, "request", delay)
    async with sandbox() as url, make_client(A) as http:
        await http.seed_sandbox(url, "inline:ephemeral-conversation-fixture", "0.170.0")
        try:
            body["model_choice"] = await turn_preview(http, kind="chat")
            first, retry = await asyncio.gather(
                *(http.post(ENDPOINT, json=body) for _ in range(2))
            )
            assert first.status_code == retry.status_code == 202
            assert first.json() == retry.json()
            sid = first.json()["session_id"]
            async with asyncio.timeout(
                40 + (runner.lease_ttl_seconds if late_reply else 0)
            ):
                while True:
                    await runner.run_once()
                    async with db() as s:
                        events = await WorkbenchRepository(s).list_events(
                            session_id=sid
                        )
                    if any(e["type"] == "turn/completed" for e in events):
                        break
                    await asyncio.sleep(0.1)
            accepted = [e["payload"] for e in events if e["type"] == "turn/accepted"]
            assert len(accepted) == 1
            assert accepted[0]["request_id"] == rid
            assert accepted[0]["agent_dispatch"]["definition_id"] == "knowbench.default"
            assert accepted[0]["agent_dispatch"]["collaboration"]["revision"] == 0
            assert any(
                "synthetic_ok_first" in str(e["payload"])
                for e in events
                if e["type"] == "item/completed"
            )
            reply = await http.get(ENDPOINT + "/" + rid)
            assert (
                reply.status_code == 200
                and reply.json()["turn_id"] == accepted[0]["turn"]["id"]
            )
            replay = await http.post(ENDPOINT, json=body)
            # POST returns the unchanged acceptance receipt. Only the owner GET
            # reports progress, including the actual turn assigned by Codex.
            assert replay.status_code == 202 and replay.json() == first.json()
            assert reply.json()["status"] == "finished"
            assert (await http.get(ENDPOINT + "/" + rid)).json() == reply.json()
            assert await runner.run_once() == 0
            async with db() as s:
                rows = await s.execute(
                    text("""
                    SELECT c.dispatch_state, c.lease_generation=l.generation,
                        l.expires_at>clock_timestamp()
                    FROM workbench_commands c
                    LEFT JOIN workbench_sandbox_leases l ON l.sandbox_id=c.sandbox_id
                    WHERE c.kind='turn.start'
                """)
                )
                assert rows.all() == [("confirmed", True, True)]
            async with make_client(B) as other:
                assert (await other.get(ENDPOINT + "/" + rid)).status_code == 404
        finally:
            await asyncio.gather(
                *(link.client.close() for link in runner.links.values() if link.client)
            )


async def test_same_question_two_sandboxes_three_orders(db, make_client, monkeypatch):
    monkeypatch.setattr(routes, "ensure_data_session", AsyncMock())
    monkeypatch.setattr(routes, "publish_commands_wakeup", AsyncMock())
    monkeypatch.setattr(routes, "knowbase_v2", lambda: None)
    runner = build_runner(
        db, publisher=RedisPublisher(None, "t"), runner_id="two-owners"
    )
    request, second = str(uuid4()), str(uuid4())
    orders = []
    async with sandbox("alpha", 2) as first_url, sandbox("beta") as second_url:
        try:
            for owner, url, marker, ids in (
                (A, first_url, "alpha", [request, second]),
                (B, second_url, "beta", [request]),
            ):
                async with make_client(owner) as client:
                    await client.seed_sandbox(
                        url, "inline:ephemeral-conversation-fixture", "0.170.0"
                    )
                    if owner == B:
                        assert (
                            await client.get(ENDPOINT + "/" + request)
                        ).status_code == 404
                    for rid in ids:
                        answer = await client.post(
                            ENDPOINT,
                            json={
                                "request_id": rid,
                                "model_choice": await turn_preview(client, kind="chat"),
                                "kind": "chat",
                                "text": "Same question",
                            },
                        )
                        assert answer.status_code == 202
                        orders.append((owner, rid, answer.json()["session_id"], marker))
            assert len({order[2] for order in orders}) == 3
            async with asyncio.timeout(70):
                while True:
                    await runner.run_once()
                    async with db() as s:
                        repo = WorkbenchRepository(s)
                        streams = [
                            await repo.list_events(session_id=row[2]) for row in orders
                        ]
                    if all(
                        any(e["type"] == "turn/completed" for e in history)
                        for history in streams
                    ):
                        break
                    await asyncio.sleep(0.15)
            turns, threads, work, participants = set(), set(), set(), set()
            for (owner, rid, sid, marker), history in zip(orders, streams, strict=True):
                (start,) = [e for e in history if e["type"] == "turn/accepted"]
                record = start["payload"]
                assigned = record["agent_dispatch"]
                assert record["request_id"] == rid
                turns.add(record["turn"]["id"])
                threads.add(record["thread_id"])
                work.add(assigned["work_id"])
                participants.add(assigned["participant_id"])
                outputs = [
                    str(e["payload"])
                    for e in history
                    if e["type"] == "item/completed"
                    and "synthetic_ok_" in str(e["payload"])
                ]
                assert len(outputs) == 1 and "synthetic_ok_" + marker in outputs[0]
                path = f"/api/workbench/sessions/{sid}/events/{start['id']}/execution"
                async with make_client(owner) as client:
                    result = await client.get(ENDPOINT + "/" + rid)
                    assert result.json()["session_id"] == sid
                    assert result.json()["turn_id"] == record["turn"]["id"]
                    evidence = await client.get(path)
                    assert (
                        evidence.status_code == 200
                        and evidence.json()["path"] == "agent"
                        and evidence.json()["reported_tokens"] == 2
                    )
                async with make_client(B if owner == A else A) as peer:
                    assert (await peer.get(path)).status_code == 404
            assert len(turns) == len(threads) == len(work) == len(participants) == 3
        finally:
            await asyncio.gather(
                *(link.client.close() for link in runner.links.values() if link.client)
            )


async def test_first_question_queued_across_sandbox_replacement(
    db, make_client, monkeypatch
):
    monkeypatch.setattr(routes, "ensure_data_session", AsyncMock())
    monkeypatch.setattr(routes, "publish_commands_wakeup", AsyncMock())
    monkeypatch.setattr(routes, "knowbase_v2", lambda: None)
    runner = build_runner(db, publisher=RedisPublisher(None, "t"), runner_id="rollout")

    async def install(url, status):
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            async with repo.transaction():
                return await repo.upsert_provisioned_sandbox(
                    owner_actor_id=A,
                    app_server_url=url,
                    token_ref="inline:ephemeral-conversation-fixture",
                    codex_version="0.170.0",
                    relay_user="u-rollout",
                    model_credential_id=await deployment_credential(repo, A),
                    status=status,
                )

    async def finished(sid, marker):
        async with asyncio.timeout(40):
            while True:
                await runner.run_once()
                async with db() as conn:
                    history = await WorkbenchRepository(conn).list_events(
                        session_id=sid
                    )
                if any(event["type"] == "turn/completed" for event in history):
                    break
                await asyncio.sleep(0.1)
        [reply] = [
            str(e["payload"])
            for e in history
            if e["type"] == "item/completed" and "synthetic_ok_" in str(e["payload"])
        ]
        assert "synthetic_ok_" + marker in reply
        [ack] = [e["payload"] for e in history if e["type"] == "turn/accepted"]
        return ack["thread_id"]

    async with (
        sandbox("prior") as prior,
        sandbox("replacement") as replacement,
        make_client(A) as http,
    ):
        try:
            sb = await install(prior, "ready")
            orders = []

            async def submit():
                body: dict[str, object] = dict(
                    request_id=str(uuid4()), kind="chat", text="Same question"
                )
                body["model_choice"] = await turn_preview(http, kind="chat")
                response = await http.post(ENDPOINT, json=body)
                assert response.status_code == 202
                orders.append((body, response.json()))
                return response.json()["session_id"]

            first = await finished(await submit(), "prior")
            queued = await submit()
            generation = runner.links[sb].generation
            assert await install(replacement, "starting") == sb
            assert await runner.run_once() == 0
            assert sb not in runner.links
            assert await install(replacement, "ready") == sb
            second = await finished(queued, "replacement")
            assert first != second and runner.links[sb].generation != generation
            for body, original in orders:
                assert (await http.post(ENDPOINT, json=body)).json() == original
                assert (await http.get(ENDPOINT + "/" + body["request_id"])).json()[
                    "status"
                ] == "finished"
            assert await runner.run_once() == 0
        finally:
            await runner._shutdown()


async def test_followup_after_tool_reload_keeps_provider_and_question_receipts(
    db, make_client, monkeypatch
):
    monkeypatch.setattr(routes, "ensure_data_session", AsyncMock())
    monkeypatch.setattr(routes, "publish_commands_wakeup", AsyncMock())
    monkeypatch.setattr(routes, "knowbase_v2", lambda: None)
    runner = build_runner(
        db, publisher=RedisPublisher(None, "t"), runner_id="resume-provider"
    )
    async with sandbox("followup", 2) as url, make_client(A) as http:
        await http.seed_sandbox(url, "inline:ephemeral-conversation-fixture", "0.170.0")

        async def submit(path, **extra):
            rid = str(uuid4())
            body = {"request_id": rid, "text": "Same question", **extra}
            body["model_choice"] = (
                await turn_preview(http, kind="chat")
                if path == ENDPOINT
                else await turn_preview(http, session=path.split("/")[-2])
            )
            accepted = await http.post(path, json=body)
            assert accepted.status_code == 202
            async with asyncio.timeout(25):
                while True:
                    await runner.run_once()
                    status = (await http.get(ENDPOINT + "/" + rid)).json()
                    if status["status"] == "finished":
                        break
                    assert status["status"] in {"accepted", "started"}
                    await asyncio.sleep(0.1)
            assert (await http.post(path, json=body)).json() == accepted.json()
            assert not await runner.run_once()
            return status

        try:
            first = await submit(ENDPOINT, kind="chat")
            sid = first["session_id"]
            async with db() as conn:
                row = await WorkbenchRepository(conn).get_session(sid)
            link = runner.links[str(row["sandbox_id"])]
            thread = row["thread_id"]
            # Detach and reload the same durable thread under another tool scope.
            await link.configure_search_scope(thread, restricted=True)
            follow = await submit(
                f"/api/workbench/sessions/{sid}/turns",
                expected_revision=row["state_version"],
                resources={"mode": "session"},
            )
            assert follow["session_id"] == sid and follow["entry"] == "followup"
            assert link.search_scopes[thread] == (False, False)
            assert follow["turn_id"] != first["turn_id"]
            assert (
                await http.get(ENDPOINT + "/" + first["request_id"])
            ).json() == first
            async with db() as conn:
                events = await WorkbenchRepository(conn).list_events(session_id=sid)
            assert [
                (e["payload"]["thread_id"], e["payload"]["request_id"])
                for e in events
                if e["type"] == "turn/accepted"
            ] == [(thread, first["request_id"]), (thread, follow["request_id"])]
        finally:
            await runner._shutdown()
