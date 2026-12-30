"""Opt-in HTTP → project services → real relay → compiled Linux Link on loopback."""

import asyncio
import importlib
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from test_workbench_agent_service import issuer
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_project_routes import finish_thread_setup
from test_workbench_projects_db import machine, paired
from test_workbench_reconnect_db import commands, environment_wait
from test_workbench_routes import make_client as make_client
from websockets.asyncio.server import serve

from app.application.workbench.machines import MachineSync
from app.infrastructure.workbench.agent_service_ws import WsAgentService
from app.infrastructure.workbench.relay_admin import WsRelayAdmin
from app.infrastructure.workbench.repository import SqlWorkbenchStores
from app.interfaces.endpoints.workbench_routes import optional_agent_service


async def test_link_checks_the_device_even_before_machine_sync(
    db, make_client, tmp_path, monkeypatch
):
    agent = os.getenv("REGISTRY_TEST_LINK_AGENT")
    if not agent:
        pytest.skip("Set REGISTRY_TEST_LINK_AGENT to the built local Link agent")
    base = Path(__file__)
    monkeypatch.syspath_prepend(
        str(base.parents[4] / "sunmoonun/infrastructure/build/component-images/relay")
    )
    authority = issuer()
    admin = uuid4().hex
    relay = importlib.import_module("relay").Relay(
        tokens={},
        public_key_pem=authority.public_pem(),
        jwt_issuer=authority.issuer,
        state_path="",
        admin_token=admin,
    )
    root = tmp_path / "workspace"
    await asyncio.to_thread((root / "same").mkdir, parents=True)
    chosen, other = str(uuid4()), str(uuid4())
    env, _ = await machine(db, roots=[str(root)], device_id=chosen)
    await paired(db)

    disconnected = asyncio.Event()

    async def observe(ws):
        try:
            await relay.handler(ws)
        finally:
            if ws.request.path == "/agent":
                disconnected.set()

    @asynccontextmanager
    async def online(device, requests=1, workspace=root, *, release="selected"):
        disconnected.clear()
        proc = await asyncio.create_subprocess_exec(
            "node",
            str(base.with_name("directory_link.mjs")),
            agent,
            str(workspace),
            url,
            device,
            release,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "SUNMOON_AGENT_HOME": str(tmp_path / "private"),
            },
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            proc.stdin.write(
                (authority.agent_token("u-1", ttl_seconds=60).token + "\n").encode()
            )
            async with asyncio.timeout(6):
                while "u-1" not in relay.agents:
                    assert proc.returncode is None
                    await asyncio.sleep(0.025)
            assert relay.agents["u-1"].machine["device_id"] == device
            yield
        finally:
            proc.stdin.close()
            try:
                out = await asyncio.wait_for(proc.stdout.read(), 5)
                await asyncio.wait_for(proc.wait(), 5)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        assert proc.returncode == 0
        assert json.loads(out.splitlines()[-1]) == {
            "metadataRequests": requests,
            "denied": requests if device != chosen else 0,
        }
        await asyncio.wait_for(disconnected.wait(), 3)
        assert not relay.agents

    async with (
        serve(observe, "127.0.0.1", 0, process_request=relay.process_request) as server,
        make_client(OWNER) as http,
    ):
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        make_client.app.dependency_overrides[optional_agent_service] = lambda: (
            WsAgentService(url, authority)
        )
        projects = "/api/workbench/projects"
        made = await http.post(
            projects, json={"request_id": str(uuid4()), "title": "Same path"}
        )
        assert made.status_code == 201
        pid = made.json()["id"]
        path = f"{projects}/{pid}/directory"
        body = {"environment_id": env, "workspace_root": str(root), "path": "same"}
        async with online(other):
            refused = await http.put(path, json=body)
            assert (
                refused.status_code == 409
                and refused.json()["code"] == "machine_not_connected"
            )
        async with online(chosen):
            result = await http.put(path, json=body)
            assert result.status_code == 200 and result.json()["environment_id"] == env

        sessions = "/api/workbench/sessions"
        new = await http.post(sessions, json={"kind": "chat"})
        sid = new.json()["session_id"]
        await finish_thread_setup(db, sid)
        session = f"{sessions}/{sid}"
        review = await http.get(session + "/work-preview", params={"project_id": pid})
        assert review.status_code == 200
        async with online(other):
            refused = await http.post(session + "/kind", json=review.json())
            assert (
                refused.status_code == 409
                and refused.json()["code"] == "machine_not_connected"
            )
            chat = (await http.get(session)).json()["session"]
            assert chat["kind"] == "chat" and chat["project_id"] is None
        async with online(chosen):
            result = await http.post(session + "/kind", json=review.json())
            assert result.status_code == 200
            work = (await http.get(session)).json()["session"]
            assert work["kind"] == "work" and work["project_id"] == pid
        replay = await http.post(session + "/kind", json=review.json())
        assert replay.status_code == 200
        assert relay.stats["service_paired"] == 4 and relay.stats["paired"] == 0

        # A real heartbeat, disconnection, then the same name, host and path on
        # another installation. MachineSync must not transfer the binding.
        sync = MachineSync(SqlWorkbenchStores(db), WsRelayAdmin(url, admin))
        async with online(chosen, requests=0, release="mismatch"):
            await sync.sync_once()
            detail = (await http.get(f"{projects}/{pid}")).json()["project"]
            assert detail["environment_id"] == env and detail["online"]
            blocked = await http.post(
                sessions, json={"kind": "expert", "project_id": pid}
            )
            assert blocked.status_code == 409
            assert blocked.json()["code"] == "environment_offline"
        await sync.sync_once()
        async with online(other, requests=0):
            for _ in range(2):
                await sync.sync_once()
            detail = (await http.get(f"{projects}/{pid}")).json()["project"]
            assert detail["environment_id"] == env and not detail["online"]
            for kind in ("work", "expert"):
                blocked = await http.post(
                    sessions, json={"kind": kind, "project_id": pid}
                )
                assert (
                    blocked.status_code == 409
                    and blocked.json()["code"] == "environment_offline"
                )
            seen = (await http.get(f"{projects}/{pid}")).json()["conversations"]
            assert [item["id"] for item in seen] == [sid]
            repeat = await http.post(session + "/kind", json=review.json())
            assert repeat.status_code == 200
        async with online(chosen, requests=0):
            await sync.sync_once()
            detail = (await http.get(f"{projects}/{pid}")).json()["project"]
            assert detail["environment_id"] == env and detail["online"]
            expert = await http.post(
                sessions, json={"kind": "expert", "project_id": pid}
            )
            assert expert.status_code == 201
            expert_id = expert.json()["session_id"]
            await finish_thread_setup(db, expert_id)
            task, _ = await environment_wait(db, env, expert_id)

        # Same installation with only a different root, then the original root.
        sibling = tmp_path / "workspace-other"
        await asyncio.to_thread(sibling.mkdir)
        async with online(chosen, requests=0, workspace=sibling):
            await sync.sync_once()
            detail = (await http.get(f"{projects}/{pid}")).json()["project"]
            assert detail["environment_id"] == env and not detail["online"]
            assert not await commands(db, "task.reconnect")
            for kind in ("work", "expert"):
                blocked = await http.post(
                    sessions, json={"kind": kind, "project_id": pid}
                )
                assert blocked.status_code == 400
                assert blocked.json()["code"] == "root_outside_whitelist"
        async with online(chosen, requests=0):
            for _ in range(2):
                await sync.sync_once()
            detail = (await http.get(f"{projects}/{pid}")).json()["project"]
            assert detail["environment_id"] == env and detail["online"]
            [probe] = await commands(db, "task.reconnect")
            assert probe["payload"] == {
                "task_id": task,
                "environment_id": env,
                "control_revision": 0,
            }
            assert str(probe["session_id"]) == expert_id
            assert not await commands(db, "task.drive")
        assert relay.stats["service_paired"] == 4 and relay.stats["paired"] == 0
