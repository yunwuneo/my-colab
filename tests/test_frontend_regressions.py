"""Run browser-independent control UI modules with a mocked fetch and clock."""

import shutil
import subprocess

import pytest

from conftest import ROOT


def run_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to test browser-independent modules")
    result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT, env={},
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr


def test_api_rate_limit_is_local_and_never_blocks_emergency_operations():
    run_node("""
import assert from 'node:assert/strict';
import { api, post } from './app/static/js/api.js';
const calls = [];
let now = 1000;
Date.now = () => now;
globalThis.fetch = async url => {
  calls.push(url);
  const limited = url.endsWith('/session/start') || url.endsWith('/stop') || url.endsWith('/status');
  return new Response(JSON.stringify({ ok: !limited }), {
    status: limited ? 429 : 200, headers: { 'Retry-After': '20' },
  });
};
const limited = { status: 429, retrySeconds: 20 };
await assert.rejects(post('/session/start'), limited);
await assert.rejects(post('/session/start'), limited);
await assert.rejects(api('/status'), limited);
await assert.rejects(api('/status?refresh=1'), limited);
await assert.rejects(post('/session/stop'), limited);
await assert.rejects(post('/session/stop'), limited);
for (const path of ['/session/cancel', '/orphans/offline-ghost/destroy', '/auth/logout', '/outputs/sync']) {
  assert.deepEqual(await post(path), { ok: true });
}
now += 20000;
await assert.rejects(post('/session/start'), limited);
assert.deepEqual(calls.map(url => url.slice('/_colab/api'.length)),
  ['/session/start', '/status', '/session/stop', '/session/stop', '/session/cancel',
   '/orphans/offline-ghost/destroy', '/auth/logout', '/outputs/sync', '/session/start']);
""")


def test_store_uses_snapshot_metrics_and_freezes_busy_idle_countdown():
    run_node("""
import assert from 'node:assert/strict';
import { current, idleRemaining, isStale, receiveEvent, setConnection, setStatus } from './app/static/js/store.js';
let now = 10;
Object.defineProperty(globalThis, 'performance', { value: { now: () => now } });
setStatus({ state: 'BUSY', run_id: 'one', server_ts: 10, metrics: {
  server_ts: 9, queue_running: 1, queue_pending: 2, idle_remaining_seconds: 60,
} });
now += 4000;
assert.equal(idleRemaining(), 60);
assert.equal(current().metrics.queue_pending, 2);
receiveEvent('state_changed', { state: 'READY', run_id: 'one', server_ts: 14 });
assert.equal(idleRemaining(), 55);
receiveEvent('download_progress', { job: { downloads: [] }, run_id: 'one', server_ts: 15 });
assert.equal(current().status.server_ts, 15);
receiveEvent('orphan_alert', { orphans: [], billing_warning: true, server_ts: 16 });
assert.equal(current().status.server_ts, 16);
assert.equal(current().status.billing_warning, true);
receiveEvent('error', { error: 'bootstrap_failed', run_id: 'one', server_ts: 17 });
assert.equal(current().status.server_ts, 17);
setConnection('offline');
now += 11000;
assert.equal(isStale(), true);
setStatus({ state: 'READY', run_id: 'one', server_ts: 28, metrics: {
  server_ts: 27, idle_remaining_seconds: 42,
} });
assert.equal(isStale(), false);
assert.equal(idleRemaining(), 41);
""")
