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


test("standby lease timeouts are diagnosed separately from other authorization failures", async () => {
  const { readFileSync } = await import("node:fs");
  const lease = readFileSync(new URL("../src/lib/audio-lease.ts", import.meta.url), "utf8");
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  assert.ok(lease.includes("export class AudioLeaseTimeoutError"));
  assert.ok(lease.includes("if (timedOut) throw new AudioLeaseTimeoutError()"));
  assert.ok(controller.includes('"standby_lease_timeout" : "standby_lease_failed"'));
});


test("standby source selects full preload before its single resource load", async () => {
  const { readFileSync } = await import("node:fs");
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const sourceSetup = controller.slice(
    controller.indexOf("const setStandbySource = (url: string) => {"),
    controller.indexOf("if (lease) {", controller.indexOf("const setStandbySource = (url: string) => {")),
  );
  assert.ok(sourceSetup.indexOf('this.standbyAudio.preload = "auto"') < sourceSetup.indexOf("this.standbyAudio.src = url"));
  assert.equal((sourceSetup.match(/this\\.standbyAudio\\.load\\(\\)/g) || []).length, 1);
  assert.ok(!controller.includes("remaining <= fade + 17"));
});
