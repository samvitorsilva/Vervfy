import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import ts from 'typescript';
import { randomUUID } from 'node:crypto';

const source = ts.transpileModule(readFileSync(new URL('../src/lib/connect-client.ts', import.meta.url), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
function setup(config) {
  const sockets = [], requests = [], timers = new Map();
  let toggles = 0, playing = true, latest, now = Date.now();
  class Socket {
    static OPEN = 1;
    readyState = 1;
    sent = [];
    constructor() { sockets.push(this); }
    send(raw) { this.sent.push(JSON.parse(raw)); }
    close() { this.readyState = 3; }
    message(value) { this.onmessage({ data: JSON.stringify(value) }); }
  }
  const modules = {
    '@/lib/api/client': { ApiError: class extends Error {}, expectOk: async r => r, apiFetch: async (path, options) => {
      requests.push({ path, options });
      return { status: 200, json: async () => path.endsWith('config') ? await (typeof config === "function" ? config() : config ?? { enabled: true, websocket_url: 'ws://localhost/ws' }) : { ticket: 'ticket' } };
    } },
    '@/lib/session-events': { listenForSessionEnd: () => () => {} },
    '@/lib/playback-controller': { getPlaybackController: () => ({
      isPlaying: () => playing, currentTrackId: () => 'track', currentPositionSeconds: () => 0,
      togglePlayback: () => { toggles++; playing = !playing; }, pause: () => { playing = false; },
    }) },
    '@/store/player-store': { usePlayerStore: { subscribe: () => () => {}, getState: () => ({ repeat: 'off', setRepeat() {} }) } },
    react: { useSyncExternalStore() {} },
  };
  const exports = {};
  const timer = fn => { const id = randomUUID(); timers.set(id, fn); return id; };
  vm.runInNewContext(source, { exports, require: id => modules[id], URL, crypto: { randomUUID },
    Date: class extends Date { static now() { return now; } },
    navigator: { userAgent: '', maxTouchPoints: 0 }, WebSocket: Socket,
    setTimeout: timer, setInterval: timer, clearTimeout: id => timers.delete(id), clearInterval: id => timers.delete(id),
  });
  const client = new exports.ConnectClient();
  client.subscribe(state => { latest = state; });
  return { client, sockets, requests, timers, advance: ms => { now += ms; }, state: () => latest, toggles: () => toggles };
}
const flush = async () => { for (let i = 0; i < 15; i++) await Promise.resolve(); };
const hello = { type: 'hello', owner_device_id: null, state: null, devices: [] };

test('cleanup during configuration cannot resurrect a connection', async () => {
  let resolve;
  const h = setup(new Promise(r => { resolve = r; }));
  const start = h.client.start();
  h.client.stop();
  resolve({ enabled: true, websocket_url: 'ws://localhost/ws' });
  await start; await flush();
  assert.equal(h.sockets.length, 0);
  assert.equal(h.timers.size, 0);
  assert.equal(h.state().status, 'disabled');
});

test('start is idempotent and playback waits for hello', async () => {
  const h = setup();
  await Promise.all([h.client.start(), h.client.start()]); await flush();
  assert.equal(h.sockets.length, 1);
  const socket = h.sockets[0]; socket.onopen();
  for (const fn of h.timers.values()) fn();
  assert.equal(socket.sent.length, 0);
  socket.message(hello);
  assert.equal(h.state().status, 'connected');
  assert.equal(socket.sent[0].type, 'claim');
  h.client.stop();
});

test('remote play does not pause an already playing track', async () => {
  const h = setup(); await h.client.start(); await flush();
  h.sockets[0].message({ type: 'command', target_device_id: h.state().deviceId, action: 'play' });
  assert.equal(h.toggles(), 0);
  h.client.stop();
});

test('out-of-order snapshots and acknowledgements cannot rewind revision', async () => {
  const h = setup(); await h.client.start(); await flush();
  const socket = h.sockets[0];
  socket.message({ ...hello, owner_device_id: 'remote', state: { revision: 10, track_id: 'new', playing: true } });
  socket.message({ type: 'snapshot', owner_device_id: 'remote', state: { revision: 9, track_id: 'old' } });
  socket.message({ type: 'state_ack', revision: 8 });
  assert.equal(h.state().revision, 10);
  assert.equal(h.state().trackId, 'new');
  h.client.stop();
});

test('late socket callbacks cannot change state after stop', async () => {
  const h = setup(); await h.client.start(); await flush();
  const socket = h.sockets[0]; h.client.stop();
  socket.onopen(); socket.message(hello); socket.onclose({ code: 1006 });
  assert.equal(h.state().status, 'disabled');
  assert.equal(h.timers.size, 0);
});

test('separate browser contexts use distinct device identities', async () => {
  const a = setup(), b = setup();
  await Promise.all([a.client.start(), b.client.start()]); await flush();
  assert.notEqual(a.state().deviceId, b.state().deviceId);
  a.client.stop(); b.client.stop();
});


test('missing playback acknowledgement closes the stalled socket for reconnection', async () => {
  const h = setup(); await h.client.start(); await flush();
  const socket = h.sockets[0]; socket.message(hello);
  assert.equal(socket.sent[0].type, 'claim');
  h.advance(16_000);
  for (const fn of h.timers.values()) fn();
  assert.equal(socket.readyState, 3);
  socket.onclose({ code: 4000 });
  assert.equal(h.state().status, 'reconnecting');
  h.client.stop();
});

test('silent socket without a hello times out', async () => {
  const h = setup(); await h.client.start(); await flush();
  h.advance(46_000);
  for (const fn of h.timers.values()) fn();
  assert.equal(h.sockets[0].readyState, 3);
  h.client.stop();
});


test('transient config failures retry without needing a page reload', async () => {
  let attempts = 0;
  const h = setup(() => {
    if (++attempts === 1) throw new Error('temporary outage');
    return { enabled: true, websocket_url: 'ws://localhost/ws' };
  });
  await h.client.start();
  assert.equal(h.state().status, 'reconnecting');
  const retry = [...h.timers.values()][0];
  h.timers.clear(); retry(); await flush(); await flush();
  assert.equal(attempts, 2);
  assert.equal(h.sockets.length, 1);
  h.client.stop();
});

test('stop cancels a pending configuration retry', async () => {
  const h = setup(() => { throw new Error('offline'); });
  await h.client.start();
  assert.equal(h.timers.size, 1);
  h.client.stop();
  assert.equal(h.timers.size, 0);
  assert.equal(h.state().status, 'disabled');
});
