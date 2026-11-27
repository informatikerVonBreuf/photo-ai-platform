import assert from "node:assert/strict";
import test from "node:test";

globalThis.localStorage = { getItem: () => null };

const calls = [];
globalThis.fetch = async (url, options = {}) => {
  calls.push({ url, options });
  return new Response(JSON.stringify({ clusters: [], reply: "ok", shootings: [] }), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
};

const { askAssistant, getClusterResult, listShootings, runClustering } = await import("../src/api/client.js");

test("shootings uses the versioned catalog endpoint", async () => {
  await listShootings();
  assert.equal(calls.at(-1).url, "/api/v1/shootings");
  assert.equal(calls.at(-1).options.method, "GET");
});

test("clustering run sends parameters as JSON", async () => {
  await runClustering("shooting 1", { threshold: 0.8 });
  const call = calls.at(-1);
  assert.equal(call.url, "/shootings/shooting 1/cluster/run");
  assert.equal(call.options.headers["Content-Type"], "application/json");
  assert.deepEqual(JSON.parse(call.options.body), { threshold: 0.8 });
  await getClusterResult("shooting-1");
  assert.equal(calls.at(-1).url, "/shootings/shooting-1/cluster/result");
});

test("assistant sends mode and bounded conversation history", async () => {
  await askAssistant("Question", "problemes", [{ role: "user", content: "Contexte" }]);
  const call = calls.at(-1);
  assert.equal(call.url, "/api/v1/assistant");
  assert.deepEqual(JSON.parse(call.options.body), {
    message: "Question",
    mode: "problemes",
    history: [{ role: "user", content: "Contexte" }],
  });
});
