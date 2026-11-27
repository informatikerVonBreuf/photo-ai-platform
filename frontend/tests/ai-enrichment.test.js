import assert from "node:assert/strict";
import test from "node:test";

globalThis.localStorage = { getItem: () => null };
globalThis.fetch = async () =>
  new Response(
    JSON.stringify({
      results: [
        {
          id: "p1",
          url: "/media/p1.jpg",
          caption: "",
          ai_caption: "Un chien court sur la plage / A dog runs on the beach",
          ai_tags: ["chien", "plage"],
        },
      ],
      photos: [
        {
          id: "p2",
          url: "/media/p2.jpg",
          ai_caption: "",
          enrichment_status: "blocked",
        },
      ],
    }),
    { status: 200, headers: { "content-type": "application/json" } },
  );

const { aiCaptionFr, listPhotos, searchImages } = await import("../src/api/client.js");

test("the French half of the bilingual AI caption is displayed", () => {
  assert.equal(aiCaptionFr({ ai_caption: "Un chat / A cat" }), "Un chat");
  assert.equal(aiCaptionFr({ ai_caption: "" }), "");
  assert.equal(aiCaptionFr({}), "");
});

test("search results expose AI caption and tags", async () => {
  const response = await searchImages({ mode: "text", query: "chien" });
  assert.equal(response.results[0].aiCaption, "Un chien court sur la plage");
  assert.deepEqual(response.results[0].aiTags, ["chien", "plage"]);
});

test("catalog photos expose the enrichment status", async () => {
  const response = await listPhotos();
  assert.equal(response.photos[0].enrichmentStatus, "blocked");
  assert.equal(response.photos[0].aiCaption, "");
});
