import assert from "node:assert/strict";
import test from "node:test";

test("api waits for Tauri bootstrap and deduplicates concurrent connect calls", async () => {
  let bootstrapCalls = 0;
  let releaseBootstrap;
  const pending = new Promise((resolve) => {
    releaseBootstrap = resolve;
  });
  const calls = [];
  const originalFetch = globalThis.fetch;
  const originalWindow = globalThis.window;
  const originalIsTauri = globalThis.isTauri;
  globalThis.isTauri = true;
  globalThis.window = {
    __TAURI_INTERNALS__: {
      invoke: async (cmd) => {
        assert.equal(cmd, "bootstrap");
        bootstrapCalls += 1;
        return pending;
      },
    },
  };
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return { ok: true, status: 200, text: async () => JSON.stringify([{ id: "a1" }]) };
  };
  try {
    const { api, connect } = await import("../src/api.ts?case=tauri-wait");
    const first = connect();
    const request = api("/discovery/assets");
    assert.equal(bootstrapCalls, 1);
    assert.equal(calls.length, 0);
    releaseBootstrap({ port: 43210, token: "secret-token", host_pid: 99 });
    await first;
    assert.deepEqual(await request, [{ id: "a1" }]);
    assert.equal(bootstrapCalls, 1);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "http://127.0.0.1:43210/api/discovery/assets");
    assert.equal(calls[0].init.headers.Authorization, "Bearer secret-token");
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.window = originalWindow;
    globalThis.isTauri = originalIsTauri;
  }
});

test("api retries bootstrap after a transient failure and reports non-JSON HTML cleanly", async () => {
  let attempts = 0;
  const originalFetch = globalThis.fetch;
  const originalWindow = globalThis.window;
  const originalIsTauri = globalThis.isTauri;
  globalThis.isTauri = true;
  globalThis.window = {
    __TAURI_INTERNALS__: {
      invoke: async () => {
        attempts += 1;
        if (attempts === 1) throw new Error("Service starting");
        return { port: 43211, token: "tok2", host_pid: 100 };
      },
    },
  };
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    text: async () => "<!doctype html><html></html>",
  });
  try {
    const { api } = await import("../src/api.ts?case=retry-html");
    await assert.rejects(() => api("/discovery/assets"), /Service starting/);
    await assert.rejects(() => api("/discovery/assets"), /The project service could not be reached\./);
    assert.equal(attempts, 2);
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.window = originalWindow;
    globalThis.isTauri = originalIsTauri;
  }
});
