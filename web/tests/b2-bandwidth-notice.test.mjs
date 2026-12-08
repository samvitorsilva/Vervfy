import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { test } from "node:test";

const source = readFileSync(new URL("../public/sw.js", import.meta.url), "utf8");

test("B2 playback 429 is passed through and reported without its signed query", async () => {
  let fetchHandler;
  let message;
  const originalResponse = { status: 429, marker: "original" };
  const self = {
    location: { origin: "https://vervfy.test" },
    clients: {
      get: async () => ({ postMessage: (value) => { message = value; } }),
    },
    addEventListener: (type, handler) => {
      if (type === "fetch") fetchHandler = handler;
    },
  };
  runInNewContext(source, {
    self,
    URL,
    fetch: async () => originalResponse,
    caches: {},
  });

  let responsePromise;
  const path = "/api/b2/objects/123e4567-e89b-12d3-a456-426614174000/content";
  const url = new URL(`${path}?purpose=playback&signature=private-token`, self.location.origin);
  fetchHandler({
    request: {
      method: "GET",
      url: url.href,
      headers: { has: (name) => name.toLowerCase() === "range" },
      destination: "audio",
      mode: "cors",
    },
    clientId: "client-1",
    respondWith: (promise) => { responsePromise = promise; },
  });

  const response = await responsePromise;
  assert.equal(response, originalResponse);
  assert.equal(message.type, "vervfy:b2-playback-bandwidth-limit");
  assert.equal(message.path, path);
  assert.equal(Object.keys(message).length, 2);
  assert.equal(JSON.stringify(message).includes("private-token"), false);
});
