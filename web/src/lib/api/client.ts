import { endLocalSession } from "@/lib/session-events";

const CSRF_PATH = "/api/csrf";

export class ApiError extends Error {
  readonly status: number;
  readonly retryAfter: number | null;

  constructor(message: string, status: number, retryAfter: number | null = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

let csrfToken: string | null = null;
let csrfRequest: Promise<string> | null = null;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function redirectToLoginOnUnauthorized(input: string, response: Response): void {
  if (
    typeof window !== "undefined" &&
    input.startsWith("/api/") &&
    response.status === 401
  ) {
    endLocalSession();

    // Do not reload the public landing page when its own session check or a
    // background request returns 401. The homepage listens for SESSION_ENDED
    // and switches to its anonymous state in place.
    const publicAuthPage = /^\/(login|register|forgot-password|reset-password|verify-email)(\/|$)/.test(
      window.location.pathname,
    );
    if (window.location.pathname !== "/" && !publicAuthPage) {
      window.location.replace("/");
    }
  }
}

async function responseError(response: Response): Promise<ApiError> {
  let message = `Request failed (${response.status})`;
  const body = await response.text().catch(() => "");

  if (body) {
    try {
      const parsed: unknown = JSON.parse(body);
      if (isRecord(parsed) && typeof parsed.detail === "string") {
        message = parsed.detail;
      }
    } catch {
      const text = body.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim();
      if (text) message = text.slice(0, 500);
    }
  }

  const retryAfterHeader = response.headers.get("Retry-After");
  const parsedRetryAfter = retryAfterHeader === null ? NaN : Number(retryAfterHeader);
  return new ApiError(
    message,
    response.status,
    Number.isFinite(parsedRetryAfter) ? parsedRetryAfter : null,
  );
}

export async function getCsrfToken(forceRefresh = false): Promise<string> {
  if (csrfToken && !forceRefresh) return csrfToken;
  if (csrfRequest && !forceRefresh) return csrfRequest;

  csrfRequest = (async () => {
    const response = await fetch(CSRF_PATH, {
      credentials: "same-origin",
      cache: "no-store",
    });
    if (!response.ok) throw await responseError(response);

    const payload: unknown = await response.json();
    if (!isRecord(payload) || typeof payload.csrf_token !== "string") {
      throw new Error("The backend returned an invalid CSRF token response.");
    }
    csrfToken = payload.csrf_token;
    return csrfToken;
  })().finally(() => {
    csrfRequest = null;
  });

  return csrfRequest;
}

export interface ApiRequestOptions {
  csrf?: boolean;
  retryCsrfOnForbidden?: boolean;
}

export async function apiFetch(
  input: string,
  init: RequestInit = {},
  options: ApiRequestOptions = {},
): Promise<Response> {
  const send = async (refreshCsrf: boolean): Promise<Response> => {
    const headers = new Headers(init.headers);
    if (options.csrf) {
      headers.set("X-CSRF-Token", await getCsrfToken(refreshCsrf));
    }

    return fetch(input, {
      ...init,
      headers,
      credentials: init.credentials ?? "same-origin",
    });
  };

  let response = await send(false);
  if (options.csrf && options.retryCsrfOnForbidden && response.status === 403) {
    response = await send(true);
  }

  redirectToLoginOnUnauthorized(input, response);
  return response;
}

export async function expectOk(response: Response): Promise<Response> {
  if (!response.ok) throw await responseError(response);
  return response;
}

const wait = (milliseconds: number, signal?: AbortSignal | null): Promise<void> =>
  new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason ?? new DOMException("The operation was aborted.", "AbortError"));
      return;
    }

    const finish = () => {
      signal?.removeEventListener("abort", abort);
      resolve();
    };
    const timeout = setTimeout(finish, milliseconds);
    const abort = () => {
      clearTimeout(timeout);
      signal?.removeEventListener("abort", abort);
      reject(signal?.reason ?? new DOMException("The operation was aborted.", "AbortError"));
    };
    signal?.addEventListener("abort", abort, { once: true });
  });

export async function fetchWithRetry(
  input: string,
  init: RequestInit = {},
  attempts = 5,
): Promise<Response> {
  let lastError: Error = new Error("The backend is unavailable.");
  const callerSignal = init.signal;

  for (let attempt = 0; attempt < attempts; attempt += 1) {
    if (callerSignal?.aborted) {
      throw callerSignal.reason ?? new DOMException("The operation was aborted.", "AbortError");
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 30_000);
    const abortController = () => controller.abort();
    callerSignal?.addEventListener("abort", abortController, { once: true });

    try {
      const response = await fetch(input, {
        ...init,
        credentials: init.credentials ?? "same-origin",
        signal: controller.signal,
      });
      redirectToLoginOnUnauthorized(input, response);
      if (
        response.status !== 408 &&
        response.status !== 429 &&
        response.status < 500
      ) {
        return response;
      }
      lastError = await responseError(response);
    } catch (error) {
      if (callerSignal?.aborted) {
        throw callerSignal.reason ?? error;
      }
      lastError =
        error instanceof Error ? error : new Error("The backend is unavailable.");
    } finally {
      clearTimeout(timeout);
      callerSignal?.removeEventListener("abort", abortController);
    }

    if (attempt < attempts - 1) {
      await wait(Math.min(2_000 * 2 ** attempt, 10_000), callerSignal);
    }
  }

  throw lastError;
}

export async function uploadWithRetry(
  path: string,
  file: File,
): Promise<Response> {
  const body = new FormData();
  body.append("file", file, file.name);

  let rateLimitRetries = 0;
  while (true) {
    const response = await apiFetch(
      path,
      { method: "POST", body },
      { csrf: true, retryCsrfOnForbidden: true },
    );

    if (response.status !== 429) {
      return expectOk(response);
    }

    const retryAfterHeader = response.headers.get("Retry-After");
    const retryAfter = retryAfterHeader === null ? NaN : Number(retryAfterHeader);
    if (Number.isFinite(retryAfter) && retryAfter > 60) {
      throw new ApiError(
        `Upload rate limited. Try again in ${Math.ceil(retryAfter / 60)} min.`,
        429,
        retryAfter,
      );
    }
    if (rateLimitRetries >= 3) {
      throw new ApiError(
        "Upload is still rate limited. Wait a few minutes and try again.",
        429,
        Number.isFinite(retryAfter) ? retryAfter : null,
      );
    }

    await wait(
      Math.min(
        30_000,
        Math.max(1_000, Number.isFinite(retryAfter) ? retryAfter * 1_000 : 1_000),
      ),
    );
    rateLimitRetries += 1;
  }
}
