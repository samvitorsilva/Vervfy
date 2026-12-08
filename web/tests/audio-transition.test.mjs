import test from "node:test";
import assert from "node:assert/strict";
import { planAudioTransition, prefetchQueueIndex } from "../src/lib/audio-transition.ts";
import { readFileSync } from "node:fs";

const i18n = readFileSync(new URL("../src/lib/i18n.tsx", import.meta.url), "utf8");

test("crossfade is off by default and still prefetches one upcoming track", () => {
  assert.deepEqual(planAudioTransition(180, false, 3), {
    crossfadeSeconds: 0,
    prefetchLeadSeconds: 5,
  });
});

test("crossfade duration is clamped to one through twelve seconds", () => {
  assert.equal(planAudioTransition(180, true, 0).crossfadeSeconds, 1);
  assert.equal(planAudioTransition(180, true, 99).crossfadeSeconds, 12);
  assert.equal(planAudioTransition(180, true, 3).crossfadeSeconds, 3);
});

test("short tracks avoid an overlap that would consume most of playback", () => {
  assert.deepEqual(planAudioTransition(6, true, 3), {
    crossfadeSeconds: 0,
    prefetchLeadSeconds: 5,
  });
});

test("prefetch lead remains bounded for the longest crossfade", () => {
  assert.deepEqual(planAudioTransition(40, true, 12), {
    crossfadeSeconds: 12,
    prefetchLeadSeconds: 17,
  });
});

test("prefetch follows queue order and wraps only when shuffle policy allows it", () => {
  assert.equal(prefetchQueueIndex(["a", "b"], 0, false, "off", null), 1);
  assert.equal(prefetchQueueIndex(["a", "b"], 1, false, "all", null), 0);
  assert.equal(prefetchQueueIndex(["a", "b"], 0, true, "all", null), null);
  assert.equal(prefetchQueueIndex(["a", "b"], 0, false, "one", null), null);
  assert.equal(prefetchQueueIndex(["a", "b"], 0, false, "all", "a"), null);
  assert.equal(prefetchQueueIndex(["a"], 0, false, "all", null), null);
});

test("crossfade settings have Portuguese, French, and Spanish translations", () => {
  const dictionaryBoundary = i18n.indexOf("const frenchSpanishTranslations:");
  assert.ok(dictionaryBoundary > 0);
  const portuguese = i18n.slice(0, dictionaryBoundary);
  const frenchSpanish = i18n.slice(dictionaryBoundary);
  for (const key of ["Crossfade", "Enable crossfade", "Crossfade length", "Blend into the next song. Gapless playback stays on when crossfade is off."]) {
    const marker = JSON.stringify(key) + ":";
    assert.ok(portuguese.includes(marker), `Missing Portuguese translation: ${key}`);
    assert.ok(frenchSpanish.includes(marker), `Missing French/Spanish translation: ${key}`);
  }
});
