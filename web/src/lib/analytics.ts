const CONSENT_KEY = "vervfy:analytics-consent:v2";
const DISTINCT_ID_KEY = "vervfy:analytics-id";
const PROJECT_KEY = process.env.NEXT_PUBLIC_POSTHOG_KEY;
const CAPTURE_URL = "https://eu.i.posthog.com/i/v0/e/";

export type PublicPage = "home" | "features" | "privacy" | "terms" | "credits";

export function getAnalyticsConsent(): "accepted" | "rejected" | null {
  if (typeof window === "undefined") return null;
  try {
    const value = window.localStorage.getItem(CONSENT_KEY);
    return value === "accepted" || value === "rejected" ? value : null;
  } catch {
    return null;
  }
}

export function saveAnalyticsConsent(value: "accepted" | "rejected"): void {
  try {
    window.localStorage.setItem(CONSENT_KEY, value);
  } catch {
    // If consent cannot be stored, analytics remains disabled for this browser.
  }
}

function getAnonymousId(): string | null {
  try {
    let id = window.localStorage.getItem(DISTINCT_ID_KEY);
    if (!id) {
      id = window.crypto.randomUUID();
      window.localStorage.setItem(DISTINCT_ID_KEY, id);
    }
    return id;
  } catch {
    return null;
  }
}

export type AccountEvent = "account_signed_up" | "account_logged_in";

export async function captureAccountEvent(
  event: AccountEvent,
  accountId: string,
  language: string,
): Promise<boolean> {
  if (
    typeof window === "undefined" ||
    !PROJECT_KEY ||
    getAnalyticsConsent() !== "accepted" ||
    !accountId
  ) return false;

  // A one-way digest lets PostHog count the same account across devices without
  // receiving Vervfy's internal account ID or any profile fields.
  try {
    const digest = await window.crypto.subtle.digest(
      "SHA-256",
      new TextEncoder().encode("vervfy-account:" + accountId),
    );
    const distinctId = "vervfy-account-" + Array.from(new Uint8Array(digest), (byte) =>
      byte.toString(16).padStart(2, "0"),
    ).join("");
    const payload = JSON.stringify({
      api_key: PROJECT_KEY,
      event,
      distinct_id: distinctId,
      properties: {
        $process_person_profile: false,
        app: "vervfy",
        language,
      },
    });

    // Use a CORS-safelisted text/plain request so the browser can read PostHog's
    // actual acknowledgement without a JSON preflight. A queued Beacon is not
    // proof of ingestion, so account markers are cleared only after this succeeds.
    const response = await fetch(CAPTURE_URL, {
      method: "POST",
      mode: "cors",
      credentials: "omit",
      referrerPolicy: "no-referrer",
      keepalive: true,
      headers: { "Content-Type": "text/plain;charset=UTF-8" },
      body: payload,
    });
    if (!response.ok) throw new Error(`posthog_http_${response.status}`);
    const result = await response.json().catch(() => null) as { status?: unknown } | null;
    if (result?.status !== "Ok") throw new Error("posthog_rejected_event");
    return true;
  } catch (error) {
    console.warn(
      "[Vervfy analytics] Account event delivery failed:",
      error instanceof Error ? error.message : "UnknownError",
    );
    return false;
  }
}

export function capturePublicPageView(page: PublicPage, language: string): void {
  if (
    typeof window === "undefined" ||
    !PROJECT_KEY ||
    getAnalyticsConsent() !== "accepted"
  ) return;

  const distinctId = getAnonymousId();
  if (!distinctId) return;

  const payload = JSON.stringify({
    api_key: PROJECT_KEY,
    event: "public_page_view",
    distinct_id: distinctId,
    properties: {
      $process_person_profile: false,
      app: "vervfy",
      page,
      language,
    },
  });

  // Beacon uses a CORS-safelisted text/plain body and doesn't need to read
  // PostHog's response, avoiding the JSON preflight that broke browser fetch.
  if (navigator.sendBeacon?.(CAPTURE_URL, payload)) return;

  // Fallback for browsers where Beacon is unavailable or its queue is full.
  // no-cors + a string body keeps this a simple request without preflight.
  void fetch(CAPTURE_URL, {
    method: "POST",
    mode: "no-cors",
    credentials: "omit",
    referrerPolicy: "no-referrer",
    keepalive: true,
    body: payload,
  }).catch((error: unknown) => {
    // Report only the delivery failure; never log the event payload or visitor ID.
    console.warn(
      "[Vervfy analytics] Could not queue PostHog event:",
      error instanceof Error ? error.name : "UnknownError",
    );
  });
}
