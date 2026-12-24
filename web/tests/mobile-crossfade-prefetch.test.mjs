import assert from "node:assert/strict";
import test from "node:test";
import { planAudioTransition, planStandbyLeaseRetry } from "../src/lib/audio-transition.ts";

test("crossfade standby authorization starts early without eagerly expanding the audio preload window", () => {
  assert.deepEqual(planAudioTransition(180, true, 3), {
    crossfadeSeconds: 3,
    prefetchLeadSeconds: 20,
  });
});

test("long crossfades get a bounded earlier standby preparation window", () => {
  assert.deepEqual(planAudioTransition(180, true, 12), {
    crossfadeSeconds: 12,
    prefetchLeadSeconds: 29,
  });
});

test("crossfade disabled keeps the existing gapless preparation window", () => {
  assert.deepEqual(planAudioTransition(180, false, 3), {
    crossfadeSeconds: 0,
    prefetchLeadSeconds: 5,
  });
});

test("short tracks do not receive a crossfade preparation window", () => {
  assert.deepEqual(planAudioTransition(6, true, 3), {
    crossfadeSeconds: 0,
    prefetchLeadSeconds: 5,
  });
});

test("playback diagnostics capture supported mobile network quality hints", async () => {
  const { readFileSync } = await import("node:fs");
  const diagnostics = readFileSync(new URL("../src/lib/playback-diagnostics.ts", import.meta.url), "utf8");
  for (const field of [
    "network_type",
    "network_effective_type",
    "network_downlink_mbps",
    "network_rtt_ms",
    "network_save_data",
  ]) {
    assert.ok(diagnostics.includes(field), `Missing network diagnostic: ${field}`);
  }
});

test("standby lease failure gets one delayed retry, never a rapid retry loop", () => {
  assert.equal(planStandbyLeaseRetry(10_000, 1), 13_000);
  assert.equal(planStandbyLeaseRetry(20_000, 2), Number.POSITIVE_INFINITY);
});
