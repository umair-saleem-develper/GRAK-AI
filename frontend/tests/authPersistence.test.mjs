import test from "node:test";
import assert from "node:assert/strict";

function makeJwt(expOffsetSeconds) {
  const header = Buffer.from(JSON.stringify({ alg: "HS256", typ: "JWT" })).toString("base64url");
  const payload = Buffer.from(
    JSON.stringify({ sub: "user-123", exp: Math.floor(Date.now() / 1000) + expOffsetSeconds }),
  ).toString("base64url");
  return `${header}.${payload}.sig`;
}

function setupMockBrowserEnv() {
  const store = new Map();
  const events = [];

  globalThis.localStorage = {
    getItem(k) {
      return store.has(k) ? store.get(k) : null;
    },
    setItem(k, v) {
      store.set(k, String(v));
    },
    removeItem(k) {
      store.delete(k);
    },
    clear() {
      store.clear();
    },
  };

  globalThis.window = {
    dispatchEvent(evt) {
      events.push(evt.type);
    },
  };

  globalThis.Event = class MockEvent {
    constructor(type) {
      this.type = type;
    }
  };

  delete globalThis.navigator;
  delete globalThis.BroadcastChannel;

  return { store, events };
}

test("expired access token triggers silent refresh once and retries original request", async () => {
  const { store, events } = setupMockBrowserEnv();
  const expiredToken = makeJwt(-300);
  const freshToken = makeJwt(1800);
  store.set("access_token", expiredToken);
  store.set("has_logged_in", "true");

  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    const authHeader = init.headers?.get ? init.headers.get("Authorization") : init.headers?.Authorization;
    calls.push({ url, authHeader, credentials: init.credentials });

    if (url === "/api/auth/refresh") {
      return {
        ok: true,
        status: 200,
        json: async () => ({ success: true, data: { access_token: freshToken } }),
      };
    }

    return {
      ok: true,
      status: 200,
      json: async () => ({ items: [] }),
    };
  };

  const { fetchWithAuth, resetAuthClientState } = await import("../lib/apiClient.js");
  resetAuthClientState();

  const res = await fetchWithAuth("/api/conversations");
  assert.equal(res.status, 200);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].url, "/api/auth/refresh");
  assert.equal(calls[0].credentials, "include");
  assert.equal(calls[1].url, "/api/conversations");
  assert.equal(calls[1].authHeader, `Bearer ${freshToken}`);
  assert.equal(store.get("access_token"), freshToken);
  assert.equal(events.length, 0);
});

test("unexpected 401 on valid-looking JWT refreshes once and avoids infinite loops", async () => {
  const { store } = setupMockBrowserEnv();
  const staleServerToken = makeJwt(1200);
  const refreshedToken = makeJwt(1800);
  store.set("access_token", staleServerToken);
  store.set("has_logged_in", "true");

  let refreshCount = 0;
  let apiCount = 0;

  globalThis.fetch = async (url, init = {}) => {
    if (url === "/api/auth/refresh") {
      refreshCount += 1;
      return {
        ok: true,
        status: 200,
        json: async () => ({ data: { access_token: refreshedToken } }),
      };
    }
    const authHeader = init.headers?.get
      ? init.headers.get("Authorization")
      : init.headers?.Authorization;
    apiCount += 1;
    // First API call 401 -> refresh -> second API call returns 401 too (must NOT loop)
    if (authHeader === `Bearer ${staleServerToken}`) {
      return { ok: false, status: 401 };
    }
    return { ok: false, status: 401 };
  };

  const { fetchWithAuth, resetAuthClientState } = await import("../lib/apiClient.js");
  resetAuthClientState();

  const res = await fetchWithAuth("/api/auth/me");
  assert.equal(res.status, 401);
  assert.equal(refreshCount, 1);
  assert.equal(apiCount, 2);
});

test("invalid refresh token (401) clears session and triggers auth-logout; 500 keeps session intact", async () => {
  const { store, events } = setupMockBrowserEnv();
  store.set("access_token", makeJwt(-60));
  store.set("has_logged_in", "true");

  // Transient 500 from backend must NOT log user out
  globalThis.fetch = async (url) => {
    if (url === "/api/auth/refresh") {
      return { ok: false, status: 500 };
    }
    throw new Error("Should not hit API while refresh failed");
  };

  const { fetchWithAuth, resetAuthClientState } = await import("../lib/apiClient.js");
  resetAuthClientState();

  await assert.rejects(() => fetchWithAuth("/api/conversations"), /server_error_500/);
  assert.equal(store.get("has_logged_in"), "true");
  assert.equal(events.length, 0);

  // Invalid refresh token (401) clears session & emits auth-logout
  globalThis.fetch = async (url) => {
    if (url === "/api/auth/refresh") {
      return { ok: false, status: 401 };
    }
    return { ok: false, status: 401 };
  };

  await assert.rejects(() => fetchWithAuth("/api/conversations"), /invalid_token/);
  assert.equal(store.has("access_token"), false);
  assert.equal(store.has("has_logged_in"), false);
  assert.deepEqual(events, ["auth-logout"]);
});

test("concurrent requests share a single /api/auth/refresh flight", async () => {
  const { store } = setupMockBrowserEnv();
  store.set("access_token", makeJwt(-120));
  store.set("has_logged_in", "true");

  const freshToken = makeJwt(1800);
  let refreshCalls = 0;

  globalThis.fetch = async (url) => {
    if (url === "/api/auth/refresh") {
      refreshCalls += 1;
      await new Promise((r) => setTimeout(r, 15));
      return {
        ok: true,
        status: 200,
        json: async () => ({ data: { access_token: freshToken } }),
      };
    }
    return { ok: true, status: 200 };
  };

  const { fetchWithAuth, resetAuthClientState } = await import("../lib/apiClient.js");
  resetAuthClientState();

  const results = await Promise.all(
    Array.from({ length: 5 }, () => fetchWithAuth("/api/auth/me")),
  );
  assert.equal(refreshCalls, 1);
  assert.ok(results.every((r) => r.status === 200));
});

test("StreamClient silently refreshes expired token before streaming without reloading", async () => {
  const { store } = setupMockBrowserEnv();
  store.set("access_token", makeJwt(-600));
  store.set("has_logged_in", "true");

  const freshToken = makeJwt(1800);
  let streamAuthHeader = null;

  globalThis.fetch = async (url, init = {}) => {
    if (url === "/api/auth/refresh") {
      return {
        ok: true,
        status: 200,
        json: async () => ({ data: { access_token: freshToken } }),
      };
    }

    streamAuthHeader = init.headers.get("Authorization");
    const encoder = new TextEncoder();
    const lines = [
      'data: {"type":"chunk","content":"Hello!"}\n\n',
      'data: {"type":"done"}\n\n',
    ];
    let idx = 0;
    return {
      ok: true,
      status: 200,
      body: {
        getReader() {
          return {
            async read() {
              if (idx < lines.length) {
                return { value: encoder.encode(lines[idx++]), done: false };
              }
              return { value: undefined, done: true };
            },
          };
        },
      },
    };
  };

  const { resetAuthClientState } = await import("../lib/apiClient.js");
  const { StreamClient } = await import("../lib/streamClient.js");
  resetAuthClientState();

  const received = [];
  let doneCalled = false;
  const sc = new StreamClient(
    "/api/chat/stream",
    (c) => received.push(c),
    null,
    (err) => {
      throw err;
    },
    () => {
      doneCalled = true;
    },
  );
  await sc.connect({ content: "hi" });
  assert.equal(streamAuthHeader, `Bearer ${freshToken}`);
  assert.deepEqual(received, ["Hello!"]);
  assert.equal(doneCalled, true);
});

test("page reload silent restore recovers session when localStorage cleared but cookie is valid", async () => {
  const { store, events } = setupMockBrowserEnv();
  const restoredToken = makeJwt(1800);

  globalThis.fetch = async (url) => {
    if (url === "/api/auth/refresh") {
      return {
        ok: true,
        status: 200,
        json: async () => ({ data: { access_token: restoredToken } }),
      };
    }
    throw new Error("Unexpected URL: " + url);
  };

  const { refreshAccessToken, resetAuthClientState } = await import("../lib/apiClient.js");
  resetAuthClientState();

  const token = await refreshAccessToken({ force: true, silent: true });
  assert.equal(token, restoredToken);
  assert.equal(store.get("access_token"), restoredToken);
  assert.equal(store.get("has_logged_in"), "true");
  assert.equal(events.length, 0);

  // Silent 401 during bootstrap when no cookie exists must not spam auth-logout event
  globalThis.fetch = async () => ({ ok: false, status: 401 });
  await assert.rejects(() => refreshAccessToken({ force: true, silent: true }), /invalid_token/);
  assert.equal(events.length, 0);
});
