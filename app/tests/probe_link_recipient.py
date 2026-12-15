"""Opt-in loopback Link audit test, using the normal isolated PostgreSQL fixture.

Run from the backend app with the relay source on PYTHONPATH and LINK_FIXTURE
pointing at the compiled Link agent directory. Use pytest tests/probe_link_recipient.py.
This calls the audit transport with a synthetic refusal, never the local permission UI.
"""

import asyncio
import json
import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from relay import Relay
from sqlalchemy import text
from test_workbench_agent_reports_db import prepare, records
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from test_workbench_machines_db import DEV_A
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from app.application.workbench.machines import MachineSync
from app.infrastructure.workbench.relay_admin import WsRelayAdmin
from app.infrastructure.workbench.repository import SqlWorkbenchStores

NODE = """
import {RelayClient} from './dist/relayClient.js'
import {createInterface} from 'node:readline'
const o=process.env
const client=new RelayClient({userId:'stage2-test',token:o.SYNTHETIC,
 relayUrl:o.RELAY_URL,codexVersion:'0.170.0',softwareVersion:'isolated',
 identity:()=>({deviceId:o.DEVICE,host:'fixture',os:'linux'}),
 localUrl:()=>o.LOCAL,roots:()=>[o.HOME],machineName:()=> 'laptop',
 ceiling:()=>({network:false,sandbox:'read-only'}),codexHome:o.HOME})
client.start()
for await(const line of createInterface({input:process.stdin})){
 const ok=await client.reportPermission(JSON.parse(line),5000)
 process.stdout.write("receipt "+String(ok)+"\\n")
}
client.stop()
"""


async def test_link_receives_only_committed_unique_audit(db):
    with TemporaryDirectory(prefix="link-audit-") as directory:
        await exercise_link(db, Path(directory))


async def exercise_link(db, tmp_path):
    _, sid, item = await prepare(db)
    _, _, second = await seed(db, owner=str(uuid4()))
    agent, sb, admin = [secrets.token_hex(24) for _ in range(3)]
    relay = Relay(
        {"stage2-test": {"agent": agent, "sandbox": sb}},
        admin_token=admin,
        state_path="",
    )
    calls = []

    async def local(ws):
        async for _ in ws:
            calls.append(1)
            await ws.close()

    async with (
        serve(relay.handler, "127.0.0.1", 0) as server,
        serve(local, "127.0.0.1", 0) as stub,
    ):
        url = "ws://127.0.0.1:" + str(server.sockets[0].getsockname()[1])
        local_url = "ws://127.0.0.1:" + str(stub.sockets[0].getsockname()[1])
        control = WsRelayAdmin(url, admin)
        sync = MachineSync(SqlWorkbenchStores(db), control)
        proc = await asyncio.create_subprocess_exec(
            "node",
            "--input-type=module",
            "-e",
            NODE,
            cwd=Path(os.environ["LINK_FIXTURE"]),
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "SUNMOON_AGENT_HOME": str(tmp_path / "isolated"),
                "LOCAL": local_url,
                "DEVICE": DEV_A,
                "RELAY_URL": url,
                "SYNTHETIC": agent,
            },
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(25):
                while "stage2-test" not in await control.agents():
                    assert proc.returncode is None
                    await asyncio.sleep(0.03)
                async with connect(url + "/sandbox") as sock:
                    await sock.send(
                        json.dumps(
                            {
                                "type": "hello",
                                "role": "sandbox",
                                "user": "stage2-test",
                                "token": sb,
                                "codex": "0.170.0",
                                "software": "isolated",
                                "proto": 1,
                            }
                        )
                    )
                    paired = json.loads(await sock.recv())
                    report = {
                        **item["report"],
                        "decision": "denied",
                        "conn": paired["conn"],
                    }

                    async def send(expected):
                        proc.stdin.write((json.dumps(report) + "\n").encode())
                        await proc.stdin.drain()
                        while not (await control.agents())["stage2-test"].get(
                            "permission_reports"
                        ):
                            assert proc.returncode is None
                            await asyncio.sleep(0.02)
                        await sync.sync_once()
                        while True:
                            line = await proc.stdout.readline()
                            assert line
                            if line.startswith(b"receipt "):
                                break
                        assert (
                            line.decode().strip() == "receipt " + str(expected).lower()
                        )
                        assert not (await control.agents())["stage2-test"].get(
                            "permission_reports"
                        )

                    await send(True)
                    await send(True)
                    assert len(await records(db, sid)) == 1
                    async with db() as conn:
                        await conn.execute(
                            text(
                                "update workbench_sessions set thread_id=:t where id=:sid"
                            ),
                            {"t": report["threadId"], "sid": second},
                        )
                        await conn.commit()
                    report["id"] = str(uuid4())
                    await send(False)
                    assert len(await records(db, sid)) == 1 and not await records(
                        db, second
                    )
                    assert calls == []
                    async with db() as conn:
                        for table in (
                            "workbench_commands",
                            "workbench_calls",
                            "workbench_approval_log",
                        ):
                            assert not await conn.scalar(
                                text(f"select count(*) from {table}")
                            )

        finally:
            if proc.returncode is None:
                proc.terminate()
            await proc.wait()
