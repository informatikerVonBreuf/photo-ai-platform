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

test("askPhotos posts the question and resolves citation media URLs", async () => {
  const { askPhotos } = await import("../src/api/client.js");
  globalThis.fetch = async (url, options = {}) => {
    calls.push({ url, options });
    return new Response(JSON.stringify({
      found: true,
      answer: "Oui [P1].",
      citations: [{ label: "P1", photo_id: "p1", url: "/media/p1.jpg" }],
    }), { status: 200, headers: { "content-type": "application/json" } });
  };
  const payload = await askPhotos("As-tu des girafes ?", { libraryId: "lib-1" });
  const call = calls.at(-1);
  assert.equal(call.url, "/api/v1/ask");
  assert.deepEqual(JSON.parse(call.options.body), { question: "As-tu des girafes ?", library_id: "lib-1" });
  assert.equal(payload.citations[0].url, "/media/p1.jpg");
});

test("askPhotosStream yields the photos before the answer", async () => {
  const { askPhotosStream } = await import("../src/api/client.js");
  const event = (name, data) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;
  const photo = { label: "P1", photo_id: "p1", url: "/media/p1.jpg" };
  const stream =
    event("retrieval", { photos: [photo] }) +
    event("answer", { found: true, answer: "Oui [P1].", citations: [photo] });
  globalThis.fetch = async (url, options = {}) => {
    calls.push({ url, options });
    return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
  };
  const seen = [];
  const answer = await askPhotosStream("As-tu des girafes ?", { onRetrieval: (r) => seen.push(r) });
  assert.equal(calls.at(-1).url, "/api/v1/ask/stream");
  assert.equal(seen[0].photos[0].photo_id, "p1");
  assert.equal(answer.found, true);
  assert.equal(answer.citations[0].url, "/media/p1.jpg");
});
