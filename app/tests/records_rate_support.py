"""A private Valkey instance with the application's actual command allowlist."""

import asyncio
import re
import shutil
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from redis.asyncio import Redis

ACL = (
    Path(__file__).resolve().parents[4]
    / "sunmoonun/gitops/components/app-platform/common/backend/redis/provision.py.j2"
)


class SlotStore:
    def __init__(self):
        self.expiry = {}
        self.now = 0

    async def mget(self, keys):
        assert 0 < len(keys) <= 64
        return ["1" if self.expiry.get(k, 0) > self.now else None for k in keys]

    async def set(self, key, value, *, nx, ex):
        assert nx and ex == 60 and key.startswith("knowbench:records:rate:")
        if self.expiry.get(key, 0) > self.now:
            return False
        self.expiry[key] = self.now + ex
        return True


@asynccontextmanager
async def restricted_clients():
    server = shutil.which("valkey-server")
    if not server or not await asyncio.to_thread(ACL.exists):
        pytest.skip("Requires valkey-server and the Redis provisioning source")
    rules = (
        (await asyncio.to_thread(ACL.read_text))
        .split("rules = [", 1)[1]
        .split("]", 1)[0]
    )
    commands = re.findall(r"'(\+[^']+)'", rules)
    with tempfile.TemporaryDirectory() as root:
        sock = Path(root, "test.sock")
        conf = Path(root, "valkey.conf")
        await asyncio.to_thread(
            conf.write_text,
            f'port 0\nunixsocket {sock}\nunixsocketperm 700\nsave ""\nappendonly no\n'
            f"user default on nopass ~knowbench:* -@all {' '.join(commands)}\n",
        )
        process = await asyncio.create_subprocess_exec(
            server, str(conf), cwd=root, stdout=asyncio.subprocess.DEVNULL
        )
        try:
            async with asyncio.timeout(5):
                while not await asyncio.to_thread(sock.exists):
                    assert process.returncode is None
                    await asyncio.sleep(0.01)
            async with (
                Redis(unix_socket_path=str(sock)) as a,
                Redis(unix_socket_path=str(sock)) as b,
            ):
                yield a, b
        finally:
            if process.returncode is None:
                process.terminate()
                await asyncio.wait_for(process.wait(), 5)
