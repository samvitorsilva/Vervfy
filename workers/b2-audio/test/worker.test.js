import test from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";

const OBJECT_ID = "123e4567-e89b-12d3-a456-426614174000";
const VERSION = "b2-version-123";
const DIGEST = "a".repeat(64);
const AUDIO = new Uint8Array([1, 2, 3, 4]);

function admission(overrides = {}) {
  return {
    object_id: OBJECT_ID,
    version: VERSION,
    size: 4,
    digest: DIGEST,
    content_type: "audio/mpeg",
    range: null,
    content_length: 4,
    status: 200,
    ...overrides,
  };
}

function request(path = `/api/b2/objects/${OBJECT_ID}/content?expires=1893456000&purpose=playback&signature=test-signature&session=test-session`, options = {}) {
  const { headers: optionHeaders, ...requestOptions } = options;
  return new Request(`https://vervfy.com${path}`, {
    ...requestOptions,
    method: requestOptions.method || "GET",
    headers: {
      Cookie: "auralis_session=session-secret; theme=dark",
      ...optionHeaders,
    },
  });
}

function response(body, status, headers = {}) {
  return new Response(body, { status, headers });
}

async function withFetch(mock, run) {
  const original = globalThis.fetch;
  globalThis.fetch = mock;
  try {
    await run();
  } finally {
    globalThis.fetch = original;
  }
}

test("rejects non-content paths and non-GET methods before network access", async () => {
  let calls = 0;
  await withFetch(async () => { calls += 1; }, async () => {
    const wrongPath = await worker.fetch(
      request("/api/b2/objects/not-an-id/content"), {},
    );
    const wrongMethod = await worker.fetch(
      request(undefined, { method: "HEAD" }), {},
    );
    assert.equal(wrongPath.status, 404);
    assert.equal(wrongMethod.status, 404);
    assert.equal(calls, 0);
  });
});

test("requires the session cookie and exactly the four signed lease parameters", async () => {
  let calls = 0;
  await withFetch(async () => { calls += 1; }, async () => {
    const noCookie = await worker.fetch(request(undefined, {
      headers: { Cookie: "theme=dark" },
    }), {});
    const extraParameter = await worker.fetch(request(
      `/api/b2/objects/${OBJECT_ID}/content?expires=1&purpose=playback&signature=x&session=y&extra=z`,
    ), {});
    assert.equal(noCookie.status, 403);
    assert.equal(extraParameter.status, 403);
    assert.equal(calls, 0);
  });
});

test("authorizes through Render and streams the exact versioned private B2 object", async () => {
  const calls = [];
  await withFetch(async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    const requestHeaders = new Headers(init?.headers || (input instanceof Request ? input.headers : undefined));
    const method = init?.method || (input instanceof Request ? input.method : "GET");
    calls.push({ url, init, requestHeaders, method });
    if (url.hostname === "vervfy.onrender.com") {
      assert.equal(url.pathname, `/api/b2/objects/${OBJECT_ID}/worker-admission`);
      assert.equal(url.searchParams.get("purpose"), "playback");
      assert.equal(method, "POST");
      assert.equal(requestHeaders.get("Cookie"), "auralis_session=session-secret");
      assert.equal(requestHeaders.get("Range"), "bytes=1-2");
      return response(JSON.stringify(admission({
        range: [1, 2], content_length: 2, status: 206,
      })), 200, { "Content-Type": "application/json" });
    }

    assert.equal(url.origin, "https://s3.us-east-005.backblazeb2.com");
    assert.equal(url.pathname, `/vervfy-aiudio/media/${OBJECT_ID}`);
    assert.equal(url.searchParams.get("versionId"), VERSION);
    assert.equal(method, "GET");
    assert.equal(requestHeaders.get("Range"), "bytes=1-2");
    assert.match(requestHeaders.get("Authorization"), /^AWS4-HMAC-SHA256 /);
    assert.equal(requestHeaders.get("Cookie"), null);
    return response(AUDIO.slice(1, 3), 206, {
      "Content-Length": "2",
      "Content-Range": "bytes 1-2/4",
      "x-amz-version-id": VERSION,
    });
  }, async () => {
    const result = await worker.fetch(request(undefined, {
      headers: {
        Range: "bytes=1-2",
      },
    }), {
      B2_KEY_ID: "test-key-id",
      B2_APPLICATION_KEY: "test-application-key",
    });
    assert.equal(result.status, 206);
    assert.equal(result.headers.get("Content-Range"), "bytes 1-2/4");
    assert.equal(result.headers.get("Content-Length"), "2");
    assert.equal(result.headers.get("Cache-Control"), "private, no-store, max-age=0, must-revalidate");
    assert.deepEqual(new Uint8Array(await result.arrayBuffer()), AUDIO.slice(1, 3));
  });
  assert.equal(calls.length, 2);
});

test("serves offline leases only as complete verified files", async () => {
  const offlinePath = `/api/b2/objects/${OBJECT_ID}/content?expires=1893456000&purpose=offline&signature=test-signature&session=test-session`;
  let b2Calls = 0;
  await withFetch(async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (url.hostname === "vervfy.onrender.com") {
      assert.equal(url.searchParams.get("purpose"), "offline");
      assert.equal(new Headers(init?.headers).get("Range"), null);
      return response(JSON.stringify(admission()), 200, { "Content-Type": "application/json" });
    }
    b2Calls += 1;
    return response(AUDIO, 200, {
      "Content-Length": "4",
      "x-amz-version-id": VERSION,
    });
  }, async () => {
    const result = await worker.fetch(request(offlinePath), {
      B2_KEY_ID: "test-key-id",
      B2_APPLICATION_KEY: "test-application-key",
    });
    assert.equal(result.status, 200);
    assert.equal(result.headers.get("X-Content-SHA256"), DIGEST);
    assert.deepEqual(new Uint8Array(await result.arrayBuffer()), AUDIO);
  });
  assert.equal(b2Calls, 1);

  let calls = 0;
  await withFetch(async () => { calls += 1; }, async () => {
    const ranged = await worker.fetch(request(offlinePath, {
      headers: { Range: "bytes=0-1" },
    }), {});
    assert.equal(ranged.status, 416);
    assert.equal(calls, 0);
  });
});

test("rejects malformed admission data without requesting B2", async () => {
  let b2Calls = 0;
  await withFetch(async (input) => {
    if (new URL(input instanceof Request ? input.url : input).hostname === "vervfy.onrender.com") {
      return response(JSON.stringify(admission({ content_length: 99 })), 200);
    }
    b2Calls += 1;
    return response(AUDIO, 200);
  }, async () => {
    const result = await worker.fetch(request(), {
      B2_KEY_ID: "test-key-id",
      B2_APPLICATION_KEY: "test-application-key",
    });
    assert.equal(result.status, 502);
    assert.equal(b2Calls, 0);
  });
});

test("rejects a B2 response with a mismatched version or length", async () => {
  await withFetch(async (input) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (url.hostname === "vervfy.onrender.com") {
      return response(JSON.stringify(admission()), 200);
    }
    return response(AUDIO, 200, {
      "Content-Length": "3",
      "x-amz-version-id": "different-version",
    });
  }, async () => {
    const result = await worker.fetch(request(), {
      B2_KEY_ID: "test-key-id",
      B2_APPLICATION_KEY: "test-application-key",
    });
    assert.equal(result.status, 502);
    assert.equal(await result.text(), "Audio provider response could not be verified");
  });
});

test("maps authorization service failures without exposing their response body", async () => {
  await withFetch(async () => response("internal details", 403), async () => {
    const result = await worker.fetch(request(), {});
    assert.equal(result.status, 403);
    assert.equal(await result.text(), "");
    assert.equal(result.headers.get("Cache-Control"), "private, no-store");
  });
});
