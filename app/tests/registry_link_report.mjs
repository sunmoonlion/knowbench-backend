// Exercise the compiled Linux Link, including its write and receipt handlers.
// The temporary relay only pairs the two local sockets. It does not apply policy.
import assert from "node:assert/strict";
import { createHash, createHmac, randomBytes } from "node:crypto";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const [agent, workspace] = process.argv.slice(2).map((v) => resolve(v));
const { WebSocketServer } = createRequire(join(agent, "package.json"))("ws");
const load = (name) =>
  import(pathToFileURL(join(agent, "dist", name + ".js")).href);
const root = join(workspace, "reports");
await mkdir(root);
const temp = await mkdtemp(join(workspace, "link-"));
const home = join(temp, "codex");
await mkdir(home);
process.env.HOME = temp;
process.env.XDG_CONFIG_HOME = temp;
process.env.SUNMOON_AGENT_HOME = join(temp, "private");
const { ExecServer } = await load("execServer");
const { RelayClient } = await load("relayClient");
const { locateCodex } = await load("paths");
const { codexBin, version } = locateCodex();
assert.equal(version, "0.170.0");
// Both fixture processes use the host's bwrap. CLI launch with bundled bwrap is a separate check.
const bwrap = "/usr/bin/bwrap";
const executor = new ExecServer({
  codexBin,
  bwrap,
  outerSandbox: true,
  roots: [root],
  codexHome: home,
  port: 0,
});

const relay = new WebSocketServer({ host: "127.0.0.1", port: 0 });
const token = randomBytes(32).toString("hex");
const options = { signal: AbortSignal.timeout(20000) };
async function receive(socket) {
  const [data] = await once(socket, "message", options);
  return JSON.parse(String(data));
}
async function connect(conn) {
  const [socket] = await once(relay, "connection", options);
  const hello = await receive(socket);
  if (hello.role !== "agent" || hello.token !== token || hello.conn !== conn)
    throw new Error("Unexpected Link handshake");
  return socket;
}

let link;
try {
  await once(relay, "listening", options);
  await executor.start();
  assert.ok(executor.sandboxed);
  let writable = true;
  link = new RelayClient({
    relayUrl: "ws://127.0.0.1:" + relay.address().port,
    userId: "registry",
    token,
    codexVersion: version,
    softwareVersion: "fixture",
    localUrl: () => executor.url,
    roots: () => [root],
    ceiling: () => ({
      sandbox: writable ? "workspace-write" : "read-only",
      network: false,
    }),
    identity: () => ({
      deviceId: "registry-linux",
      host: "local",
      os: "linux",
    }),
    codexHome: home,
    linuxSandbox: { enabled: true, bwrap },
  });
  link.start();
  const control = await connect();
  control.send(JSON.stringify({ type: "welcome" }));
  control.send(JSON.stringify({ type: "open", conn: "report" }));
  const socket = await connect("report");
  let seq = 0;
  async function call(method, params, id = ++seq) {
    socket.send(JSON.stringify({ id, method, params }));
    const reply = await receive(socket);
    assert.equal(reply.id, id);
    return reply;
  }

  const started = await call("initialize", {
    clientName: "registry-acceptance",
  });
  assert.ok(started.result);
  socket.send(JSON.stringify({ method: "initialized", params: {} }));
  const target = join(root, "report.txt");
  const path = pathToFileURL(target).href;
  const captured = await readFile(
    join(agent, "test", "linux-write-policy-" + version + ".json"),
    "utf8",
  );
  const sandbox = JSON.parse(
    captured.replaceAll("file:///tmp/project", pathToFileURL(root).href),
  );
  async function read() {
    const { result } = await call("fs/readFile", { path, sandbox: null });
    return Buffer.from(result.dataBase64, "base64").toString("utf8");
  }
  // Verify the protected path before carrying the returned bytes to the workbench.
  const content = "Synthetic monthly report";
  const dataBase64 = Buffer.from(content).toString("base64");
  const request = { path, dataBase64, sandbox };
  await writeFile(target, "draft", { flag: "wx" });
  assert.equal(await read(), "draft");
  await writeFile(target, "external edit");
  assert.equal((await call("fs/writeFile", request)).error.code, -32015);
  assert.equal(
    (await call("fs/writeFile", { ...request, sandbox: null })).error.code,
    -32001,
  );
  assert.equal(await read(), "external edit");

  // One write, then a read-only lookup on a different connection using only the digest.
  const id = "smw1-" + randomBytes(32).toString("hex");
  assert.deepEqual((await call("fs/writeFile", request, id)).result, {});
  const body = await read();
  assert.equal(body, content);
  socket.close();
  control.send(JSON.stringify({ type: "open", conn: "receipt" }));
  const lookup = await connect("receipt");
  async function receipt() {
    lookup.send(
      JSON.stringify({
        type: "file-receipt-v1",
        lookup: createHash("sha256").update(id).digest("hex"),
      }),
    );
    const reply = await receive(lookup);
    assert.equal(reply.type, "file-receipt-v1");
    return reply.proof;
  }
  const proof = await receipt();
  assert.equal(proof.state, "written");
  if (
    proof.mac !==
    createHmac("sha256", id).update("file-receipt-v1:written").digest("hex")
  )
    throw new Error("Receipt does not match the original write");
  writable = false;
  assert.equal(await receipt(), null);
  process.stdout.write(JSON.stringify({ body }) + "\n");
} finally {
  link?.stop();
  for (const client of relay.clients) client.terminate();
  relay.close();
  await executor.stop();
  await rm(temp, { recursive: true, force: true });
}
