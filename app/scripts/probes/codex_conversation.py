"""One real, network-disabled app-server and an in-container Responses fixture."""

import asyncio
import json
import os
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from codex_capabilities_probe import Handler, captures


class IsolatedReply(Handler):
    def response_item(self, rid):
        item = super().response_item(rid)
        item["content"][0]["text"] = "synthetic_ok_" + os.environ["SANDBOX_MARKER"]
        return item


def setup():
    home = Path("/tmp/conversation")
    home.mkdir(mode=0o700)
    assert Path(os.environ["CODEX_HOME"]) == home
    token = home / "token"
    token.write_text("ephemeral-conversation-fixture")
    provider = ThreadingHTTPServer(("127.0.0.1", 0), IsolatedReply)
    threading.Thread(target=provider.serve_forever, daemon=True).start()
    (home / "config.toml").write_text(f"""
model = "kimi-k3"
model_provider = "kimi"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
[features]
multi_agent = false
multi_agent_v2 = false
apps = false
goals = false
shell_tool = false
view_image = false
[model_providers.kimi]
name = "Synthetic conversation fixture"
base_url = "http://127.0.0.1:{provider.server_port}/v1"
wire_api = "responses"
supports_websockets = false
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
""")
    (home / "environments.toml").write_text("include_local = false\n")
    return token, provider


async def main():
    token, provider = setup()
    proc = await asyncio.create_subprocess_exec(
        "codex",
        "app-server",
        "--listen",
        "ws://127.0.0.1:47800",
        "--ws-auth",
        "capability-token",
        "--ws-token-file",
        str(token),
        cwd="/tmp",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=sys.stderr,
    )
    try:
        async with asyncio.timeout(15):
            while True:
                if proc.returncode is not None:
                    raise RuntimeError("app-server unavailable")
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", 47800)
                    break
                except ConnectionRefusedError:
                    await asyncio.sleep(0.05)

        # Transport bytes only. The actual WebSocket handshake and messages go
        # unmodified between the KnowBench client and Codex in the container.
        async def incoming():
            while chunk := await asyncio.to_thread(os.read, 0, 65536):
                writer.write(chunk)
                await writer.drain()

        async def outgoing():
            while chunk := await reader.read(65536):
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()

        print("ready", flush=True)
        async with asyncio.timeout(70):
            tasks = [asyncio.create_task(incoming()), asyncio.create_task(outgoing())]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
        writer.close()
        await writer.wait_closed()
    finally:
        if proc.returncode is None:
            proc.terminate()
        await proc.wait()
        provider.shutdown()
        print("requests=" + json.dumps(len(captures)), file=sys.stderr, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
