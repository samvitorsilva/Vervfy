import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const i18n = readFileSync(new URL("../src/lib/i18n.tsx", import.meta.url), "utf8");
const loader = readFileSync(new URL("../src/lib/language-dictionaries.ts", import.meta.url), "utf8");
const rootLayout = readFileSync(new URL("../src/app/layout.tsx", import.meta.url), "utf8");
const portuguese = readFileSync(new URL("../src/lib/translations/pt.ts", import.meta.url), "utf8");
const frenchSpanish = readFileSync(new URL("../src/lib/translations/fr-es.ts", import.meta.url), "utf8");
const library = readFileSync(new URL("../src/components/library-app.tsx", import.meta.url), "utf8");
const playback = readFileSync(new URL("../src/lib/playback-controller.ts", import.meta.url), "utf8");

const notificationKeys = [
  "Cover updated.",
  "Cover removed.",
  "Track details saved.",
  "No audio files found in that selection.",
  "Uploading {completed}/{total}…",
  "{count} tracks uploaded; the rest were rate limited. Try again later.",
  "Saved {added} tracks; {failed} failed: {error}",
  "Saved {count} track to your library.",
  "Saved {count} tracks to your library.",
  "Upload failed: {error}",
  "{count} uploads failed: {error}",
  "Those tracks were already in your library.",
  "Cover lookup queued.",
  "Updated your Rediscover playlist.",
  "Created your Rediscover playlist.",
  "Saved offline tracks could not be loaded from this browser.",
  "Renamed playlist to “{name}”.",
  "Created “{name}”.",
  "Your account is still loading. Try again shortly.",
  "Removed “{name}” from offline storage.",
  "Downloaded “{name}” for offline listening.",
  "Removed “{track}” from “{playlist}”.",
  "Could not share this song.",
  "Song details copied to clipboard.",
  "Sharing is not available in this browser.",
  "“{name}” will play next.",
  "Added “{name}” to the queue.",
  "Shuffle on",
  "Shuffle off",
  "Repeat: off",
  "Repeat: all",
  "Repeat: one",
  "Added to “{name}”.",
  "Added “{name}” to the playlist.",
  "Library changes could not be synced: {error}",
  "Removed “{name}” from your library, but its local offline copy could not be cleared.",
  "Removed “{name}” from your library.",
  "Could not retry cover lookup.",
  "Could not save this track offline.",
  "Could not remove the track.",
  "The track could not restart. Please try again.",
  "The track could not start. Please try again.",
  "Playback stopped while buffering. Check your connection and try again.",
  "Press play to start.",
  "Playback is temporarily unavailable because the B2 bandwidth limit has been reached."
];

test("notification keys exist in Brazilian Portuguese, French and Spanish", () => {
  for (const key of notificationKeys) {
    const marker = JSON.stringify(key) + ":";
    assert.ok(portuguese.includes(marker), "Missing Portuguese: " + key);
    assert.ok(frenchSpanish.includes(marker), "Missing French/Spanish: " + key);
  }
});

test("toast display translates raw controller messages and repeat mode uses explicit keys", () => {
  assert.ok(library.includes('className="toast">{t(toast)}</div>'));
  assert.ok(!library.includes('notify(t(`Repeat: '));
  assert.ok(library.includes('next === "off" ? "Repeat: off" : next === "all" ? "Repeat: all" : "Repeat: one"'));
  assert.ok(playback.includes(JSON.stringify("The track could not start. Please try again.")));
});

test("locale dictionaries are split into lazy chunks and loaded for the server render", () => {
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
