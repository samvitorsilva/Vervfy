const CONSENT_KEY = "vervfy:analytics-consent";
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

export function capturePublicPageView(page: PublicPage, language: string): void {
  if (
    typeof window === "undefined" ||
    !PROJECT_KEY ||
    getAnalyticsConsent() !== "accepted"
  ) return;

  const distinctId = getAnonymousId();
  if (!distinctId) return;

  const payload = {
    api_key: PROJECT_KEY,
    event: "public_page_view",
    distinct_id: distinctId,
    properties: {
      $process_person_profile: false,
      app: "vervfy",
      page,
      language,
    },
  };

  void fetch(CAPTURE_URL, {
    method: "POST",
    mode: "cors",
    credentials: "omit",
    referrerPolicy: "no-referrer",
    keepalive: true,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  })
    .then((response) => {
      if (!response.ok) {
        console.warn("[Vervfy analytics] PostHog rejected an event:", response.status);
      }
    })
    .catch((error: unknown) => {
      // Report only the delivery failure; never log the event payload or visitor ID.
      console.warn(
        "[Vervfy analytics] Could not reach PostHog:",
        error instanceof Error ? error.name : "UnknownError",
      );
    });
}
