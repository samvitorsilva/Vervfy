import assert from "node:assert/strict";
import test from "node:test";

import {
  artworkCacheEntryId,
  dedupeArtworkRequest,
  MAX_ACCOUNT_ARTWORK_CACHE_BYTES,
  planArtworkCacheWrite,
} from "../src/lib/private-artwork-cache.ts";
import { trackThumbnailUrl } from "../src/lib/artwork-url.ts";

test("track artwork URLs request display-sized thumbnails without losing version keys", () => {
  assert.equal(
    trackThumbnailUrl("/api/tracks/track-one/cover?v=3", 128),
    "/api/tracks/track-one/cover?v=3&size=128",
  );
  assert.equal(
    trackThumbnailUrl("https://images.example/artist.jpg", 128),
    "https://images.example/artist.jpg",
  );
});

test("artwork cache keys stay separate for each account", () => {
  const source = "/api/tracks/track-one/cover?size=128";
  assert.notEqual(artworkCacheEntryId("account-a", source), artworkCacheEntryId("account-b", source));
});

test("artwork cache evicts oldest entries within an account quota", () => {
  const plan = planArtworkCacheWrite(
    [
      { id: "old", size: 20, savedAt: 1 },
      { id: "newer", size: 10, savedAt: 2 },
    ],
    "incoming",
    16,
    24,
  );
  assert.deepEqual(plan, { removeIds: ["old", "newer"], store: true });
  assert.deepEqual(
    planArtworkCacheWrite([], "oversized", 9 * 1024 * 1024),
    { removeIds: [], store: false },
  );
  assert.deepEqual(
    planArtworkCacheWrite(
      [
        { id: "old", size: 1, savedAt: 1 },
        { id: "new", size: 1, savedAt: 2 },
      ],
      "incoming",
      1,
      100,
      2,
    ),
    { removeIds: ["old"], store: true },
  );
  assert.equal(MAX_ACCOUNT_ARTWORK_CACHE_BYTES, 32 * 1024 * 1024);
});

test("simultaneous artwork requests share one fetch promise", async () => {
  const pending = new Map();
  let calls = 0;
  let finish;
  const load = () => {
    calls += 1;
    return new Promise((resolve) => { finish = resolve; });
  };
  const first = dedupeArtworkRequest(pending, "account-a:cover", load);
  const second = dedupeArtworkRequest(pending, "account-a:cover", load);
  assert.equal(first, second);
  assert.equal(calls, 1);
  finish("image");
  assert.deepEqual(await Promise.all([first, second]), ["image", "image"]);
  assert.equal(pending.size, 0);
});
