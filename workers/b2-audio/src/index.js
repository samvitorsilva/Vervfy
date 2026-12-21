import { AwsClient } from "aws4fetch";

const API_ORIGIN = "https://vervfy.onrender.com";
const S3_ORIGIN = "https://s3.us-east-005.backblazeb2.com";
const BUCKET = "vervfy-aiudio";
const OBJECT_PATH = /^\/api\/b2\/objects\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/content$/i;
const AUDIO_TYPES = new Set([
  "audio/mpeg", "audio/mp4", "audio/flac", "audio/ogg",
  "audio/wav", "audio/x-wav", "audio/aac",
]);

function error(status, message) {
  return new Response(message, {
    status,
    headers: {
      "Cache-Control": "private, no-store",
      "Content-Type": "text/plain; charset=utf-8",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

function sessionCookie(request) {
  const cookie = request.headers.get("Cookie") || "";
  const match = cookie.match(/(?:^|;\s*)auralis_session=([^;]+)/);
  return match ? `auralis_session=${match[1]}` : null;
}

function validAdmission(value, objectId, purpose) {
  return value && value.object_id === objectId &&
    typeof value.version === "string" && value.version.length > 0 &&
    typeof value.digest === "string" && /^[0-9a-f]{64}$/.test(value.digest) &&
    value.version !== "null" && value.version.length <= 1024 &&
    Number.isSafeInteger(value.size) && value.size > 0 && value.size <= 64 * 1024 * 1024 &&
    Number.isSafeInteger(value.content_length) && value.content_length > 0 &&
    value.content_length <= value.size &&
    AUDIO_TYPES.has(value.content_type) &&
    (purpose === "offline"
      ? value.status === 200 && value.range === null && value.content_length === value.size
      : value.status === 200 && value.range === null ||
        value.status === 206 && Array.isArray(value.range) &&
      value.range.length === 2 &&
      Number.isSafeInteger(value.range[0]) &&
      Number.isSafeInteger(value.range[1]) &&
      value.range[0] >= 0 && value.range[1] >= value.range[0] &&
      value.range[1] < value.size &&
      value.range[1] - value.range[0] + 1 === value.content_length);
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const match = OBJECT_PATH.exec(url.pathname);
    if (!match || request.method !== "GET") return error(404, "Not found");

    const objectId = match[1].toLowerCase();
    const expires = url.searchParams.get("expires");
    const purpose = url.searchParams.get("purpose");
    const signature = url.searchParams.get("signature");
    const session = url.searchParams.get("session");
    const cookie = sessionCookie(request);

    if (!cookie || !expires || !signature || !session ||
        !["playback", "offline"].includes(purpose) || url.searchParams.size !== 4) {
      return error(403, "Playback authorization required");
    }
    if (purpose === "offline" && request.headers.has("Range")) {
      return error(416, "Offline download requires the complete object");
    }

    // The Render API verifies the account, current session, signed lease and object ownership.
    // Only the session cookie and bounded playback capability cross this boundary.
    const admissionUrl = new URL(
      `/api/b2/objects/${objectId}/worker-admission`, API_ORIGIN,
    );
    for (const key of ["expires", "purpose", "signature", "session"]) {
      admissionUrl.searchParams.set(key, url.searchParams.get(key));
    }
    const admissionHeaders = new Headers({
      "Cookie": cookie,
      "Accept": "application/json",
    });
    const rangeHeader = request.headers.get("Range");
    if (rangeHeader) admissionHeaders.set("Range", rangeHeader);

    let admissionResponse;
    try {
      admissionResponse = await fetch(admissionUrl, {
        method: "POST",
        headers: admissionHeaders,
        redirect: "manual",
        cf: { cacheTtl: 0, cacheEverything: false },
      });
    } catch (cause) {
      console.error("[vervfy-audio] Render admission request failed", {
        errorName: cause?.name || "UnknownError",
      });
      return error(502, "Playback authorization service unavailable");
    }
    if (!admissionResponse.ok) {
      console.error("[vervfy-audio] Render admission rejected playback", {
        status: admissionResponse.status,
      });
      // Preserve authorization statuses without exposing internal API details.
      if ([401, 403, 404, 416, 429].includes(admissionResponse.status)) {
        const headers = new Headers({
          "Cache-Control": "private, no-store",
          "X-Content-Type-Options": "nosniff",
        });
        const contentRange = admissionResponse.headers.get("Content-Range");
        if (admissionResponse.status === 416 && contentRange) {
          headers.set("Content-Range", contentRange);
        }
        return new Response(null, { status: admissionResponse.status, headers });
      }
      return error(502, "Playback authorization failed");
    }

    let admission;
    try {
      admission = await admissionResponse.json();
    } catch (cause) {
      console.error("[vervfy-audio] Render admission returned invalid JSON", {
        errorName: cause?.name || "UnknownError",
      });
      return error(502, "Invalid playback authorization");
    }
    if (!validAdmission(admission, objectId, purpose)) {
      console.error("[vervfy-audio] Render admission payload failed validation");
      return error(502, "Invalid playback authorization");
    }

    const s3Url = new URL(
      `/${BUCKET}/media/${objectId}`, S3_ORIGIN,
    );
    s3Url.searchParams.set("versionId", admission.version);
    const upstreamHeaders = new Headers();
    if (admission.range) {
      upstreamHeaders.set("Range", `bytes=${admission.range[0]}-${admission.range[1]}`);
    }

    try {
      const signer = new AwsClient({
        accessKeyId: env.B2_KEY_ID,
        secretAccessKey: env.B2_APPLICATION_KEY,
        service: "s3",
        region: "us-east-005",
      });
      const upstream = await signer.fetch(s3Url, {
        method: "GET",
        headers: upstreamHeaders,
        redirect: "manual",
      });

      const expectedStatus = admission.status;
      const expectedRange = admission.range
        ? `bytes ${admission.range[0]}-${admission.range[1]}/${admission.size}`
        : null;
      const actualLength = Number(upstream.headers.get("Content-Length"));
      const validProviderResponse =
        upstream.status === expectedStatus &&
        upstream.headers.get("x-amz-version-id") === admission.version &&
        Number.isSafeInteger(actualLength) &&
        actualLength === admission.content_length &&
        (!expectedRange || upstream.headers.get("Content-Range") === expectedRange);

      if (!validProviderResponse || !upstream.body) {
        console.error("[vervfy-audio] B2 response failed verification", {
          status: upstream.status,
          expectedStatus,
          versionMatches: upstream.headers.get("x-amz-version-id") === admission.version,
          contentLengthMatches: Number.isSafeInteger(actualLength) &&
            actualLength === admission.content_length,
          contentRangeMatches: !expectedRange ||
            upstream.headers.get("Content-Range") === expectedRange,
          hasBody: Boolean(upstream.body),
        });
        await upstream.body?.cancel();
        return error(502, "Audio provider response could not be verified");
      }

      const headers = new Headers({
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store, max-age=0, must-revalidate",
        "Content-Length": String(admission.content_length),
        "Content-Type": admission.content_type,
        "X-Content-Type-Options": "nosniff",
      });
      if (purpose === "offline") headers.set("X-Content-SHA256", admission.digest);
      if (expectedRange) headers.set("Content-Range", expectedRange);
      return new Response(upstream.body, {
        status: expectedStatus,
        headers,
      });
    } catch (cause) {
      const errorMessage = String(cause?.message || "Unknown error")
        .replace(/https?:\/\/\S+/g, "[url]")
        .slice(0, 200);
      console.error("[vervfy-audio] B2 request failed", {
        errorName: cause?.name || "UnknownError",
        errorMessage,
        causeName: cause?.cause?.name || undefined,
      });
      return error(502, "Audio provider is temporarily unavailable");
    }
  },
};
