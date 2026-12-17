const REGION = "us-east-005";
const BUCKET = "vervfy-aiudio";
const S3_HOST = "s3.us-east-005.backblazeb2.com";
const UUID_PATH = /^\/_audio\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;
const LEASE_KEYS = ["expires", "purpose", "signature", "session"];

function error(status, message) {
  return new Response(message, {
    status,
    headers: {
      "Cache-Control": "private, no-store, max-age=0",
      "Content-Type": "text/plain; charset=utf-8",
      "X-Content-Type-Options": "nosniff",
      "Referrer-Policy": "no-referrer",
    },
  });
}

function hex(bytes) {
  return [...new Uint8Array(bytes)].map((value) => value.toString(16).padStart(2, "0")).join("");
}

async function sha256(value) {
  return hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value)));
}

async function hmac(key, value, format = "raw") {
  const imported = await crypto.subtle.importKey(
    "raw", key, { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const result = new Uint8Array(await crypto.subtle.sign("HMAC", imported, new TextEncoder().encode(value)));
  return format === "hex" ? [...result].map((v) => v.toString(16).padStart(2, "0")).join("") : result;
}

function queryString(params) {
  return [...params.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([key, value]) => `${encodeURIComponent(key)}=${encodeURIComponent(value)}`)
    .join("&");
}

async function signedS3Request(env, objectId, version, range) {
  const now = new Date();
  const amzDate = now.toISOString().replace(/[:-]|\.\d{3}/g, "");
  const date = amzDate.slice(0, 8);
  const path = `/${BUCKET}/media/${objectId}`;
  const params = new URLSearchParams({ versionId: version });
  const canonicalQuery = queryString(params);
  const headers = {
    ...(range ? { range } : {}),
    "x-amz-content-sha256": "UNSIGNED-PAYLOAD",
    "x-amz-date": amzDate,
  };
  const canonicalHeaderValues = { host: S3_HOST, ...headers };
  const signedHeaders = Object.keys(canonicalHeaderValues).sort().join(";");
  const canonicalHeaders = Object.entries(canonicalHeaderValues)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([key, value]) => `${key}:${value.trim()}\n`)
    .join("");
  const canonicalRequest = [
    "GET", path, canonicalQuery, canonicalHeaders, signedHeaders, "UNSIGNED-PAYLOAD",
  ].join("\n");
  const scope = `${date}/${REGION}/s3/aws4_request`;
  const stringToSign = [
    "AWS4-HMAC-SHA256", amzDate, scope, await sha256(canonicalRequest),
  ].join("\n");
  const secret = new TextEncoder().encode(`AWS4${env.B2_APPLICATION_KEY}`);
  const dateKey = await hmac(secret, date);
  const regionKey = await hmac(dateKey, REGION);
  const serviceKey = await hmac(regionKey, "s3");
  const signingKey = await hmac(serviceKey, "aws4_request");
  const signature = await hmac(signingKey, stringToSign, "hex");
  const authorization = `AWS4-HMAC-SHA256 Credential=${env.B2_KEY_ID}/${scope}, SignedHeaders=${signedHeaders}, Signature=${signature}`;
  return fetch(`https://${S3_HOST}${path}?${canonicalQuery}`, {
    method: "GET",
    headers: { ...headers, Authorization: authorization },
    redirect: "manual",
  });
}

function parseLease(url) {
  const keys = [...url.searchParams.keys()].sort();
  if (keys.length !== LEASE_KEYS.length || keys.some((key, i) => key !== [...LEASE_KEYS].sort()[i])) return null;
  const expires = url.searchParams.get("expires");
  const purpose = url.searchParams.get("purpose");
  const signature = url.searchParams.get("signature");
  const session = url.searchParams.get("session");
  if (!/^\d{10}$/.test(expires || "") || purpose !== "playback" ||
      !/^[0-9a-f]{64}$/.test(signature || "") || !/^[0-9a-f]{64}$/.test(session || "")) return null;
  return { expires, purpose, signature, session };
}

export default {
  async fetch(request, env) {
    if (request.method !== "GET" && request.method !== "HEAD") return error(405, "Method not allowed");
    const url = new URL(request.url);
    const match = UUID_PATH.exec(url.pathname);
    if (!match || url.origin !== "https://vervfy.com") return error(404, "Not found");
    if (!env.BACKEND_ORIGIN || !/^https:\/\/[a-z0-9.-]+(?::\d+)?$/.test(env.BACKEND_ORIGIN) ||
        !env.B2_KEY_ID || !env.B2_APPLICATION_KEY) return error(503, "Audio delivery is not configured");

    const lease = parseLease(url);
    if (!lease) return error(403, "Invalid playback lease");
    const cookie = request.headers.get("Cookie");
    if (!cookie || cookie.length > 8192) return error(401, "Authentication required");

    const admissionUrl = new URL(
      `/api/b2/objects/${match[1]}/worker-admission`, env.BACKEND_ORIGIN,
    );
    for (const [key, value] of Object.entries(lease)) admissionUrl.searchParams.set(key, value);
    const range = request.headers.get("Range");
    const admissionResponse = await fetch(admissionUrl, {
      method: "POST",
      headers: {
        Cookie: cookie,
        ...(range ? { Range: range } : {}),
        Accept: "application/json",
        "Cache-Control": "no-store",
      },
      redirect: "manual",
    });
    if (!admissionResponse.ok) {
      if (admissionResponse.status === 401 || admissionResponse.status === 403) return error(admissionResponse.status, "Playback authorization failed");
      if (admissionResponse.status === 416) return new Response(null, {
        status: 416,
        headers: { "Cache-Control": "private, no-store", "Accept-Ranges": "bytes", ...(admissionResponse.headers.get("Content-Range") ? { "Content-Range": admissionResponse.headers.get("Content-Range") } : {}) },
      });
      if (admissionResponse.status === 429) return error(429, "Playback bandwidth limit reached");
      return error(503, "Playback authorization unavailable");
    }

    let admission;
    try { admission = await admissionResponse.json(); } catch { return error(502, "Invalid playback authorization response"); }
    if (!admission || admission.object_id !== match[1] ||
        typeof admission.version !== "string" || !admission.version ||
        !Number.isSafeInteger(admission.size) || admission.size < 1 ||
        !Number.isSafeInteger(admission.content_length) || admission.content_length < 1 ||
        !Number.isInteger(admission.status) || ![200, 206].includes(admission.status) ||
        !(admission.range === null || (Array.isArray(admission.range) && admission.range.length === 2 &&
          admission.range.every(Number.isSafeInteger) && admission.range[0] >= 0 &&
          admission.range[1] >= admission.range[0] && admission.range[1] < admission.size &&
          admission.range[1] - admission.range[0] + 1 === admission.content_length))) {
      return error(502, "Invalid playback authorization response");
    }
    if ((admission.status === 200) !== (admission.range === null)) return error(502, "Invalid playback range");
    const approvedRange = admission.range
      ? `bytes=${admission.range[0]}-${admission.range[1]}`
      : null;

    const upstream = await signedS3Request(env, match[1], admission.version, approvedRange);
    if (upstream.status !== admission.status ||
        upstream.headers.get("x-amz-version-id") !== admission.version ||
        Number(upstream.headers.get("content-length")) !== admission.content_length) {
      await upstream.body?.cancel();
      return error(502, "Audio storage response did not match authorization");
    }
    const contentRange = admission.range
      ? `bytes ${admission.range[0]}-${admission.range[1]}/${admission.size}`
      : null;
    if (contentRange && upstream.headers.get("content-range") !== contentRange) {
      await upstream.body?.cancel();
      return error(502, "Audio range response did not match authorization");
    }
    return new Response(request.method === "HEAD" ? null : upstream.body, {
      status: admission.status,
      headers: {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store, max-age=0, must-revalidate",
        "Content-Length": String(admission.content_length),
        "Content-Type": typeof admission.content_type === "string" &&
          /^audio\/[a-z0-9.+-]+$/i.test(admission.content_type) ? admission.content_type : "audio/mpeg",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        ...(contentRange ? { "Content-Range": contentRange } : {}),
      },
    });
  },
};
