// Only a temporary workspace and a loopback relay. The caller supplies a short-lived token on stdin.
import assert from "node:assert/strict";
import { once } from "node:events";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";

const [agent, root, relayUrl, deviceId, release] = process.argv.slice(2);
assert.match(relayUrl, /^ws:\/\/127\.0\.0\.1:\d+$/);
const control = createInterface({ input: process.stdin });
const [token] = await once(control, "line");
const load = (name) =>
  import(pathToFileURL(join(agent, "dist", name + ".js")).href);
const { RelayClient } = await load("relayClient");
const { LINK_VERSION, CODEX_VERSION } = await load("enginePin");
assert.ok(release === "selected" || release === "mismatch");
const link = new RelayClient({
  relayUrl,
  userId: "u-1",
  token,
  codexVersion: CODEX_VERSION,
  softwareVersion: release === "mismatch" ? "directory-test" : LINK_VERSION,
  machineName: () => "laptop",
  localUrl: () => {
    throw new Error("Unexpected execution channel");
  },
  roots: () => [root],
  identity: () => ({ deviceId, host: "fixture", os: "linux" }),
  ceiling: () => ({ sandbox: "read-only", network: false }),
});
link.start();
await once(control, "close");
link.stop();
assert.equal(link.stats.connections, 0);
console.log(
  JSON.stringify({
    metadataRequests: link.stats.service.requests,
    denied: link.stats.service.denied,
  }),
);
