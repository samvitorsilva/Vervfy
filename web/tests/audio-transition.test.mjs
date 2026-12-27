import test from "node:test";
import assert from "node:assert/strict";
import { hasBufferedAudioLead, planAudioTransition, prefetchQueueIndex } from "../src/lib/audio-transition.ts";
import { readFileSync } from "node:fs";

const portuguese = readFileSync(new URL("../src/lib/translations/pt.ts", import.meta.url), "utf8");
const frenchSpanish = readFileSync(new URL("../src/lib/translations/fr-es.ts", import.meta.url), "utf8");
const i18n = readFileSync(new URL("../src/lib/i18n.tsx", import.meta.url), "utf8");
const loader = readFileSync(new URL("../src/lib/language-dictionaries.ts", import.meta.url), "utf8");
const rootLayout = readFileSync(new URL("../src/app/layout.tsx", import.meta.url), "utf8");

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
  for (const key of ["Crossfade", "Enable crossfade", "Crossfade length", "Blend into the next song. Gapless playback stays on when crossfade is off."]) {
    const marker = JSON.stringify(key) + ":";
    assert.ok(portuguese.includes(marker), `Missing Portuguese translation: ${key}`);
    assert.ok(frenchSpanish.includes(marker), `Missing French/Spanish translation: ${key}`);
  }
});

test("queue prefetch respects repeat, shuffle, and stop-after-current-track rules", () => {
  const queue = ["a", "b", "c"];
  assert.equal(prefetchQueueIndex(queue, 0, false, "off", null), 1);
  assert.equal(prefetchQueueIndex(queue, 2, false, "off", null), 0);
  assert.equal(prefetchQueueIndex(queue, 0, true, "off", null), null);
  assert.equal(prefetchQueueIndex(queue, 0, false, "one", null), null);
  assert.equal(prefetchQueueIndex(queue, 1, false, "all", "b"), null);
  assert.equal(prefetchQueueIndex(queue, 0, false, "all", "b"), 1);
});

test("cancelling an already-empty standby element is a no-op", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const cancel = controller.slice(
    controller.indexOf("private cancelStandby"),
    controller.indexOf("private restorePlayback"),
  );
  assert.match(cancel, /const hasStandbyState =/);
  assert.match(cancel, /if \(!hasStandbyState\) return;/);
  assert.ok(
    cancel.indexOf("if (!hasStandbyState) return;") < cancel.indexOf('this.standbyAudio.load()'),
    "an empty standby element must not be reset",
  );
});

test("sleep timer expiry cancels standby audio in both timer modes", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const endedHandler = controller.slice(
    controller.indexOf("private readonly onEnded"),
    controller.indexOf("private readonly onVisibilityChange"),
  );
  const sleepTimerHandler = controller.slice(
    controller.indexOf("private checkSleepTimer"),
    controller.indexOf("private cancelAttempt"),
  );
  assert.match(endedHandler, /sleepTimerEndTrackId[\s\S]*?this\.cancelStandby\(\)/);
  assert.match(sleepTimerHandler, /this\.cancelStandby\(\)[\s\S]*?this\.audio\.pause\(\)/);
});

test("manual volume changes update the active crossfade volume baseline", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const app = readFileSync(new URL("../src/components/library-app.tsx", import.meta.url), "utf8");
  assert.match(controller, /setVolume\(volume: number, muted: boolean\)/);
  assert.match(controller, /this\.transitionVolume = nextVolume/);
  assert.match(app, /controller\.setVolume\(volume, muted\)/);
  assert.match(app, /getPlaybackController\(\)\?\.setVolume\(nextVolume, nextVolume === 0\)/);
});

test("crossfade promotion detaches the outgoing pause handler before stopping it", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const promotion = controller.slice(
    controller.indexOf("private promoteStandby"),
    controller.indexOf("private cancelTransition"),
  );
  assert.ok(promotion.indexOf("this.detachAudioListeners(outgoing)") < promotion.indexOf("outgoing.pause()"));
});

test("volume changes preserve crossfade progress even when volume reaches zero", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  assert.match(controller, /private transitionProgress = 0/);
  assert.match(controller, /this\.audio\.volume = nextVolume \* \(1 - this\.transitionProgress\)/);
  assert.match(controller, /this\.standbyAudio\.volume = nextVolume \* this\.transitionProgress/);
});

test("natural end pause does not cancel a background crossfade before handoff", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const pauseHandler = controller.slice(
    controller.indexOf("private readonly onPause"),
    controller.indexOf("private readonly onEnded"),
  );
  assert.match(pauseHandler, /if \(this\.audio\.ended\) return/);
  assert.ok(
    pauseHandler.indexOf("if (this.audio.ended) return") <
      pauseHandler.indexOf("this.cancelTransition()"),
    "natural end must be left to onEnded before transition cleanup",
  );
});

test("background standby handoff requires real standby playback progress", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const handoff = controller.slice(
    controller.indexOf("private handoffStandby"),
    controller.indexOf("private promoteStandby"),
  );
  assert.match(handoff, /this\.standbyAudio\.paused/);
  assert.match(handoff, /!this\.standbyHasProgressed/);
  assert.match(controller, /private readonly onStandbyTimeUpdate/);
});

test("keyboard seeks and lyrics restart route through playback controller", () => {
  const app = readFileSync(new URL("../src/components/library-app.tsx", import.meta.url), "utf8");
  const lyrics = readFileSync(new URL("../src/components/lyrics-overlay.tsx", import.meta.url), "utf8");
  assert.match(app, /controller\.seekTo\(target\)/);
  assert.match(lyrics, /controller\.seekTo\(0\)/);
  assert.match(lyrics, /controller\.startTrack\(activeTrack\.id\)/);
});

test("local player and lyrics seeks use the playback controller", () => {
  const app = readFileSync(new URL("../src/components/library-app.tsx", import.meta.url), "utf8");
  const lyrics = readFileSync(new URL("../src/components/lyrics-overlay.tsx", import.meta.url), "utf8");
  assert.match(app, /controller\.seekTo\(position\)/);
  assert.match(lyrics, /controller\.seekTo\(nextTime\)/);
});

test("seeks issued before media metadata are applied when duration becomes available", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const seek = controller.slice(controller.indexOf("seekTo(position: number)"), controller.indexOf("applyRemotePlayback"));
  const metadata = controller.slice(controller.indexOf("private readonly onMetadata"), controller.indexOf("private readonly onSeeked"));
  assert.match(seek, /this\.pendingSeekPosition = target/);
  assert.match(seek, /this\.pendingSeekTrackId = this\.currentTrackId\(\)/);
  assert.match(metadata, /this\.pendingSeekTrackId === this\.currentTrackId\(\)/);
  assert.match(metadata, /Number\.isFinite\(this\.audio\.duration\)/);
  assert.match(metadata, /this\.audio\.currentTime = Math\.min\(this\.audio\.duration, pendingSeek\)/);
  const beginTrack = controller.slice(controller.indexOf("private beginTrack"), controller.indexOf("private runPlaybackAttempt"));
  assert.match(beginTrack, /this\.pendingSeekTrackId !== trackId/);
  assert.match(beginTrack, /this\.pendingSeekPosition = null/);
});

test("media-session and automatic restart seeks use the shared seek path", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  assert.match(controller, /\["seekto", \(details\) => \{[\s\S]*?this\.seekTo\(details\.seekTime/);
  assert.match(controller, /private seek\(offset: number\): void \{[\s\S]*?this\.seekTo\(currentTime \+ offset\)/);
  assert.match(controller, /if \(automatic && state\.repeat === "one" && !skipFailedTrack\) \{\s*this\.seekTo\(0\)/);
  assert.match(controller, /if \(this\.audio\.currentTime > 3\) \{\s*this\.seekTo\(0\)/);
});

test("invalidating an audio lease aborts stale renewal and prevents late cache writes", () => {
  const lease = readFileSync(new URL("../src/lib/audio-lease.ts", import.meta.url), "utf8");
  assert.match(lease, /private pendingAbort: AbortController \| null = null/);
  assert.match(lease, /private generation = 0/);
  assert.match(lease, /const generation = this\.generation/);
  assert.match(lease, /generation !== this\.generation \|\| this\.disposed/);
  assert.match(lease, /if \(this\.pending === pending\)/);
  const invalidate = lease.slice(lease.indexOf("  invalidate(): void"), lease.indexOf("  dispose(): void"));
  assert.match(invalidate, /this\.generation \+= 1/);
  assert.match(invalidate, /this\.pendingAbort\?\.abort\(\)/);
  assert.match(invalidate, /this\.pending = null/);
});

test("the first failed media attempt refreshes its signed lease before retrying", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const failure = controller.slice(controller.indexOf("private handlePlaybackFailure"), controller.indexOf("private pauseAtQueueEnd"));
  assert.match(failure, /const refreshSignedUrl = Boolean\(attempt\.lease\) && !attempt\.signedUrlRefreshed/);
  assert.match(failure, /if \(refreshSignedUrl\) \{\s*attempt\.signedUrlRefreshed = true;\s*attempt\.lease\?\.invalidate\(\)/);
  assert.match(failure, /attempt\.retrySource = refreshSignedUrl \? null : reusableSignedSource/);
});

test("crossfade requires buffered runway beyond the fade before starting or promoting", () => {
  assert.equal(hasBufferedAudioLead(10, [{ start: 0, end: 13.9 }], 4), false);
  assert.equal(hasBufferedAudioLead(10, [{ start: 0, end: 14 }], 4), true);
  assert.equal(hasBufferedAudioLead(10, [{ start: 0, end: 9.9 }, { start: 10.1, end: 20 }], 1), false);
  assert.equal(hasBufferedAudioLead(10, [{ start: 10, end: 11 }], 1), true);
});

test("a paused standby element aborts crossfade and restores outgoing audio", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const crossfade = controller.slice(
    controller.indexOf("private beginCrossfade"),
    controller.indexOf("private handoffStandby"),
  );
  assert.match(crossfade, /incomingHasPlayed && incoming\.paused[\s\S]*?handleStandbyFailure\(new Event\("pause"\)\)/);
  assert.match(crossfade, /handleStandbyFailure[\s\S]*?outgoing\.volume = this\.transitionVolume/);
});

test("standby source selects full preload before assigning src without a second load", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const transition = controller.slice(
    controller.indexOf("private updateStandbyTransition"),
    controller.indexOf("private beginCrossfade"),
  );
  const sourceSetup = transition.slice(
    transition.indexOf("const setStandbySource"),
    transition.indexOf("if (lease)"),
  );
  assert.match(sourceSetup, /preload = "auto";[\s\S]*?src = url;[\s\S]*?load\(\)/);
  assert.doesNotMatch(transition, /preload = "metadata"/);
  assert.equal((transition.match(/this\.standbyAudio\.load\(\)/g) ?? []).length, 1);
});

test("crossfade refreshes the standby lease after a transient play rejection", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const crossfade = controller.slice(
    controller.indexOf("private beginCrossfade"),
    controller.indexOf("private handoffStandby"),
  );
  const rejection = crossfade.slice(crossfade.indexOf("}).catch((error: unknown) =>"));
  assert.match(rejection, /errorName !== "NotAllowedError"/);
  assert.match(rejection, /this\.standbyRetryNeeded = true/);
  assert.match(rejection, /this\.scheduleStandbyRetry\(trackId, generation\)/);
});

test("crossfade controller gates fade start and promotion on one second of buffered lead", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  assert.match(controller, /this\.hasBufferedLead\(this\.standbyAudio, 1\)/);
  assert.match(controller, /this\.hasBufferedLead\(incoming, 1\)/);
});

test("final timeupdate advances the queue if a mobile browser misses ended", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const transition = controller.slice(
    controller.indexOf("private updateStandbyTransition"),
    controller.indexOf("private beginCrossfade"),
  );
  assert.match(transition, /if \(remaining <= 0\.05\) \{\s*this\.onEnded\(\);\s*return;/);
});

test("recovered standby progress explicitly re-arms crossfade with one second of buffer", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const transition = controller.slice(controller.indexOf("private updateStandbyTransition"), controller.indexOf("private beginCrossfade"));
  const progress = controller.slice(controller.indexOf("private readonly onStandbyProgress"), controller.indexOf("private readonly onStandbyError"));
  assert.match(transition, /hasBufferedLead\(this\.standbyAudio, 1\)/);
  assert.doesNotMatch(transition, /hasBufferedLead\(this\.standbyAudio, fade \+ 1\)/);
  assert.match(progress, /this\.updateStandbyTransition\(\)/);
});
test("failed standby preloads refresh the lease and recover when connectivity returns", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const retry = controller.slice(controller.indexOf("private scheduleStandbyRetry"), controller.indexOf("private cancelStandby"));
  assert.match(retry, /Math\.min\(8_000, 750 \* 2 \*\* Math\.min\(this\.standbyRetryCount, 4\)\)/);
  assert.match(retry, /if \(!navigator\.onLine\) return/);
  assert.match(retry, /lease\.invalidate\(\)/);
  assert.match(retry, /lease\.source\(\)\.then\(reload\)/);
  assert.match(controller, /addEventListener\("stalled", this\.onStandbyStalled\)/);
  assert.match(controller, /addEventListener\("progress", this\.onStandbyProgress\)/);
  const stalled = controller.slice(controller.indexOf("private readonly onStandbyStalled"), controller.indexOf("private scheduleStandbyRetry"));
  assert.match(stalled, /this\.standbyTransitionBlocked = true/);
  assert.doesNotMatch(stalled, /scheduleStandbyRetry/);
  assert.match(controller, /standbyRetryNeeded \|\| this\.standbyAudio\.error/);
  const online = controller.slice(controller.indexOf("private readonly onOnline"), controller.indexOf("private readonly onError"));
  assert.match(online, /this\.standbySource === null/);
  assert.match(online, /this\.scheduleStandbyRetry/);
});

test("visibility diagnostics snapshot both audio elements", () => {
  const diagnostics = readFileSync(new URL("../src/lib/playback-diagnostics.ts", import.meta.url), "utf8");
  const listener = diagnostics.slice(
    diagnostics.indexOf('this.listen(document, "visibilitychange"'),
    diagnostics.indexOf('this.listen(window, "pagehide"'),
  );
  assert.match(listener, /this\.record\(event, this\.getRole\(active\), active\)/);
  assert.match(listener, /this\.record\(event, this\.getRole\(standby\), standby\)/);
});

test("crossfade-off starts a buffered silent standby immediately before the boundary", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const transition = controller.slice(
    controller.indexOf("private updateStandbyTransition"),
    controller.indexOf("private beginCrossfade"),
  );
  assert.match(transition, /fade === 0[\s\S]*?remaining <= 0\.75/);
  assert.match(transition, /readyState >= HTMLMediaElement\.HAVE_FUTURE_DATA/);
  assert.match(transition, /hasBufferedLead\(this\.standbyAudio, 1\)/);
  assert.match(transition, /this\.standbyAudio\.volume = 0/);
  assert.match(transition, /this\.standbyAudio\.play\(\)/);
  assert.match(transition, /standbyGaplessStarting/);
});

test("gapless standby is reset on pause and standby cancellation", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  const pause = controller.slice(controller.indexOf("  pause(): void"), controller.indexOf("  stop(): void"));
  const cancel = controller.slice(controller.indexOf("  private cancelStandby(): void"), controller.indexOf("  private restorePlayback"));
  assert.match(pause, /this\.standbyGaplessStarting = false/);
  assert.match(cancel, /this\.standbyGaplessStarting = false/);
});

test("Android audio-focus restoration resumes only when playback is still wanted", () => {
  const controller = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");
  assert.match(controller, /audioSession\?\.state === "interrupted"/);
  assert.match(controller, /audioSession\?\.state === "active"/);
  assert.match(controller, /addEventListener\("statechange", this\.onAudioSessionChange\)/);
  assert.match(controller, /removeEventListener\("statechange", this\.onAudioSessionChange\)/);
  assert.match(controller, /document\.addEventListener\("resume", this\.onVisibilityChange\)/);
  assert.match(controller, /window\.addEventListener\("focus", this\.onVisibilityChange\)/);
  const restore = controller.slice(controller.indexOf("private restorePlayback"), controller.indexOf("private restoreFailedNetworkAttempt"));
  assert.match(restore, /attempt\?\.wantsPlayback/);
  assert.match(restore, /this\.audio\.paused/);
});

test("locale dictionaries are split into lazy chunks and loaded before client language changes", () => {
  assert.ok(!i18n.includes("const translations:"));
  assert.ok(!i18n.includes("const frenchSpanishTranslations:"));
  assert.ok(loader.includes('await import("./translations/pt")'));
  assert.ok(loader.includes('await import("./translations/fr-es")'));
  assert.ok(rootLayout.includes("await loadLanguageDictionary(language)"));
  assert.ok(rootLayout.includes("initialDictionary={dictionary}"));
  const switchStart = i18n.indexOf("const nextDictionary = await loadLanguageDictionary(next)");
  const switchEnd = i18n.indexOf("const t = useCallback", switchStart);
  const switchCode = i18n.slice(switchStart, switchEnd);
  assert.ok(switchCode.indexOf("setDictionary(nextDictionary)") < switchCode.indexOf("updateLanguage(next)"));
});
