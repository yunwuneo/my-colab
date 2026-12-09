"""Run browser-independent control UI modules with a mocked fetch and clock."""

import json
import shutil
import subprocess

import pytest

from app.services.session_manager import DOWNLOAD_HTTP_ERRORS
from worker.bootstrap_comfyui import DOMAINS, DOWNLOAD_ERRORS, SUBDIRS

from conftest import ROOT


DOM_STUB = """
class TestNode {
  constructor(tag, text = '') {
    this.tag = tag;
    this.text = text;
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.classList = { add() {} };
  }
  set innerHTML(value) { throw new Error('Unexpected HTML sink'); }
  set outerHTML(value) { throw new Error('Unexpected HTML sink'); }
  insertAdjacentHTML() { throw new Error('Unexpected HTML sink'); }
  setAttribute(key, value) { this.attributes[key] = value; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  addEventListener() {}
  get lastElementChild() { return this.children.filter(child => child instanceof TestNode).at(-1); }
  matches(selectors) { return selectors.split(', ').includes(this.tag); }
  get textContent() {
    return this.text + this.children.map(child => typeof child === 'string' ? child : child.textContent).join('');
  }
  set textContent(value) {
    this.text = String(value);
    this.children = [];
  }
}
globalThis.Node = TestNode;
const elements = {};
globalThis.document = {
  createElement: tag => new TestNode(tag),
  createElementNS: (_, tag) => new TestNode(tag),
  createTextNode: value => new TestNode('#text', value),
  createDocumentFragment: () => new TestNode('#fragment'),
  getElementById: id => elements[id] ??= new TestNode('div'),
  addEventListener() {},
};
"""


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


def test_download_url_parser_matches_vm_domains_directories_and_path_limits():
    run_node(r"""
import assert from 'node:assert/strict';
import {
  cleanFilename, DOMAINS, inferSubdir, parseDownloadUrl, splitTargetPrefix, SUBDIRS, validTargetPath,
} from './app/static/js/utils/url_parser.js';

for (const domain of DOMAINS) {
  assert.equal(parseDownloadUrl('https://' + domain + '/model.bin').domain, domain);
}
for (const url of [
  'http://huggingface.co/model.bin', 'https://huggingface.co.example.invalid/model.bin',
  'https://nothf.co/model.bin', 'https://hf.co.example.invalid/model.bin',
  'https://account@huggingface.co/model.bin', 'https://huggingface.co:444/model.bin',
  'https://huggingface.co\\@example.invalid/model.bin', 'https://huggingface.co/has whitespace',
]) assert.equal(parseDownloadUrl(url).error, 'invalid_download_url', url);

assert.equal(parseDownloadUrl('https://www.huggingface.co:443/model.bin').token, 'HF_TOKEN');
assert.equal(parseDownloadUrl('https://hf.co/model.bin').token, 'HF_TOKEN');
assert.equal(parseDownloadUrl('https://cdn.hf.co/model.bin').token, null);
assert.equal(parseDownloadUrl('https://www.civitai.com/model.bin').token, 'CIVITAI_TOKEN');

const hf = 'https://huggingface.co';
for (const query of [
  'token=', '%74oken=synthetic', 'Api_Key=synthetic', 'x-amz-signature=synthetic',
  'label=hf_offline_fixture_token', 'label=prefix%3Ahf_offline_fixture_token',
]) assert.equal(parseDownloadUrl(hf + '/model.bin?' + query).error, 'url_secret_query_forbidden');
assert.equal(parseDownloadUrl(hf + '/model.bin?download=true').filename, 'model.bin');

for (const prefix of ['', 'datasets/', 'spaces/']) {
  const base = hf + '/' + prefix + 'owner/repo/';
  const blob = parseDownloadUrl(base + 'blob/main/model.bin?download=true');
  assert.equal(blob.fix, 'resolve');
  assert.equal(blob.replacement, base + 'resolve/main/model.bin?download=true');
  assert.equal(parseDownloadUrl(blob.replacement).filename, 'model.bin');
}
assert.equal(parseDownloadUrl(hf + '/model.bin#readme').replacement, hf + '/model.bin');
assert.equal(parseDownloadUrl('https://civitai.com/models/123/example').fix, 'civitai-page');
const civitai = parseDownloadUrl('https://www.civitai.com/api/download/models/123?type=Model');
assert.equal(civitai.manualFilename, true);
assert.equal(civitai.filename, '');
assert.equal(civitai.token, 'CIVITAI_TOKEN');

assert.equal(SUBDIRS.size, 20);
for (const subdir of SUBDIRS) {
  assert.equal(inferSubdir(['owner', 'repo', subdir.toUpperCase(), 'model.bin']), subdir);
  assert.equal(validTargetPath(subdir, 'nested/model.bin'), true);
}
for (const [name, subdir] of [
  ['anime_lora-v1.safetensors', 'loras'], ['anime-vae.bin', 'vae'], ['myControlNet.bin', 'controlnet'],
  ['ip-adapter.bin', 'ipadapter'], ['settings.yml', 'configs'], ['unknown.bin', null],
]) assert.equal(inferSubdir([name]), subdir);
assert.equal(inferSubdir(['loras', 'vae', 'model.bin']), 'vae');

assert.equal(cleanFilename(' ..模板/1:测试.safetensors. '), '模板_1_测试.safetensors');
assert.equal(cleanFilename('a'.repeat(201)).length, 200);
assert.equal(new TextEncoder().encode(cleanFilename('模'.repeat(86))).length, 249);
assert.equal(parseDownloadUrl(hf + '/loras/%E6%A8%A1%3A1.bin').filename, '模_1.bin');
for (const name of ['', 'a//b', '../model.bin', '.hidden', 'file.', 'file ', 'file\n', 'x:bad',
  'x\\bad', 'a'.repeat(201), '模'.repeat(84), '模'.repeat(86) + '/good.bin']) {
  assert.equal(validTargetPath('loras', name), false, JSON.stringify(name));
}
assert.equal(validTargetPath('loras', '模'.repeat(85) + '/' + '模'.repeat(83)), true);
assert.equal(validTargetPath('unknown', 'model.bin'), false);
assert.deepEqual(splitTargetPrefix('loras/nested/model.bin'), { subdir: 'loras', filename: 'nested/model.bin' });
assert.equal(splitTargetPrefix('loras/'), null);
assert.equal(splitTargetPrefix('unknown/model.bin'), null);
assert.equal(splitTargetPrefix('model.bin'), null);
""")
    run_node(f"""
import assert from 'node:assert/strict';
import {{ DOMAINS, SUBDIRS }} from './app/static/js/utils/url_parser.js';
assert.deepEqual([...DOMAINS].sort(), {json.dumps(sorted(DOMAINS))});
assert.deepEqual([...SUBDIRS].sort(), {json.dumps(sorted(SUBDIRS))});
""")


def test_byte_size_for_vm_disk_and_download_progress():
    run_node("""
import assert from 'node:assert/strict';
import { byteSize } from './app/static/js/utils/format.js';
for (const [bytes, label] of [
  [0, '0 B'], [1023, '1023 B'], [1024, '1.0 KiB'], [1536, '1.5 KiB'],
  [1024 ** 2, '1.0 MiB'], [2.5 * 1024 ** 3, '2.5 GiB'],
  [null, '—'], [NaN, '—'], [-1, '—'], [Infinity, '—'], ['1024', '—'],
]) assert.equal(byteSize(bytes), label);
""")


def test_store_model_download_events_ignore_stale_updates_and_reset_across_runs():
    run_node("""
import assert from 'node:assert/strict';
import { current, receiveEvent } from './app/static/js/store.js';
const disk = { total_bytes: 1000, free_bytes: 850 };
const item = { id: 'one', state: 'downloading' };
const download = { items: [item], supported: true, vm_disk: disk };
receiveEvent('snapshot', {
  run_id: 'run-a', state: 'READY', server_ts: 10, model_downloads: [], downloads_supported: null, vm_disk: null,
});
receiveEvent('model_downloads', { ...download, run_id: 'run-a', server_ts: 11 });
assert.deepEqual(current().status.model_downloads, [item]);
assert.equal(current().status.downloads_supported, true);
assert.deepEqual(current().status.vm_disk, disk);

const last = current();
receiveEvent('model_downloads', { ...download, items: [], run_id: 'run-a', server_ts: 9 });
receiveEvent('model_downloads', { ...download, items: [], run_id: 'different', server_ts: 12 });
assert.equal(current(), last);
receiveEvent('state_changed', { state: 'BUSY', run_id: 'run-a', server_ts: 12 });
assert.deepEqual(current().status.model_downloads, [item]);
receiveEvent('state_changed', { state: 'ALLOCATING', run_id: 'run-b', server_ts: 13 });
assert.deepEqual(current().status.model_downloads, []);
assert.equal(current().status.downloads_supported, null);
assert.equal(current().status.vm_disk, null);
receiveEvent('model_downloads', { ...download, run_id: 'run-a', server_ts: 14 });
assert.deepEqual(current().status.model_downloads, []);
receiveEvent('model_downloads', { items: [], supported: false, vm_disk: disk, run_id: 'run-b', server_ts: 15 });
assert.equal(current().status.downloads_supported, false);
assert.deepEqual(current().status.vm_disk, disk);
""")


def test_download_api_wrappers_and_chinese_messages_cover_backend_codes():
    codes = sorted(set(DOWNLOAD_ERRORS).union(
        *DOWNLOAD_HTTP_ERRORS.values(),
        {"vm_agent_unavailable", "vm_downloads_unsupported", "downloads_unsupported_for_driver", "validation_error"},
    ))
    run_node(rf"""
import assert from 'node:assert/strict';
import {{ cancelModelDownload, enqueueModelDownload, errorMessage, getSessionDownloads }} from './app/static/js/api.js';
for (const code of {json.dumps(codes)}) {{
  assert.match(errorMessage(code), /\p{{Script=Han}}/u, code);
}}
const requests = [];
globalThis.fetch = async (path, options) => {{
  requests.push([path, options]);
  return new Response(JSON.stringify({{ error: 'vm_agent_unavailable' }}), {{ status: 503 }});
}};
globalThis.location = {{ replace: () => assert.fail('Unexpected login redirect') }};
const data = {{ url: 'https://huggingface.co/file.bin', path: 'loras/file.bin' }};
const error = {{ status: 503, code: 'vm_agent_unavailable' }};
const signal = new AbortController().signal;
await assert.rejects(getSessionDownloads(signal), error);
await assert.rejects(enqueueModelDownload(data), error);
await assert.rejects(cancelModelDownload('test/id'), error);
assert.deepEqual(requests.map(([path, options]) => [path, options.method, options.headers['X-Requested-With']]), [
  ['/_colab/api/session/downloads', 'GET', undefined],
  ['/_colab/api/session/downloads', 'POST', 'my-colab'],
  ['/_colab/api/session/downloads/test%2Fid/cancel', 'POST', 'my-colab'],
]);
assert.equal(requests[0][1].signal, signal);
assert.deepEqual(JSON.parse(requests[1][1].body), data);
""")


def test_store_keeps_slot_runs_and_telemetry_separate_and_preserves_legacy_image_snapshot():
    run_node("""
import assert from 'node:assert/strict';
import { current, getSlot, idleRemaining, receiveEvent } from './app/static/js/store.js';
let now = 0;
Object.defineProperty(globalThis, 'performance', { value: { now: () => now } });
receiveEvent('snapshot', { state: 'READY', run_id: 'legacy', server_ts: 1, metrics: {
  server_ts: 1, idle_remaining_seconds: 30,
} });
assert.equal(getSlot().status, current().status);
assert.equal(getSlot('text').status, null);
assert.equal(idleRemaining(), 30);
receiveEvent('state_changed', { state: 'BUSY', run_id: 'legacy', server_ts: 2 });
assert.equal(current().status.state, 'BUSY');

const image = { state: 'READY', run_id: 'image', metrics: { server_ts: 3, idle_remaining_seconds: 60 } };
const text = { state: 'READY', run_id: 'text', metrics: { server_ts: 3, idle_remaining_seconds: 40 } };
receiveEvent('snapshot', { server_ts: 3, billing_warning: false, slots: { image, text } });
const imageStatus = getSlot('image').status;
const imageMetrics = getSlot('image').metrics;
assert.equal(current().status.run_id, 'image');
assert.equal(current().metrics, imageMetrics);

receiveEvent('state_changed', { slot: 'text', state: 'BUSY', run_id: 'text', server_ts: 4 });
receiveEvent('metrics', { slot: 'text', run_id: 'text', server_ts: 4, idle_remaining_seconds: 40 });
now = 2500;
assert.equal(idleRemaining('text'), 40);
assert.equal(idleRemaining(), 57.5);
receiveEvent('download_progress', { slot: 'text', run_id: 'text', job: { id: 'text-job' }, server_ts: 5 });
receiveEvent('error', { slot: 'text', run_id: 'text', error: 'text-error', server_ts: 6 });
assert.equal(getSlot('text').status.job.id, 'text-job');
assert.equal(getSlot('text').status.error, 'text-error');
assert.equal(getSlot('image').status, imageStatus);
assert.equal(current().metrics, imageMetrics);
assert.equal(current().status.error, undefined);
assert.equal(current().status.state, 'READY');
assert.equal(current().status.slots.text.state, 'BUSY');

receiveEvent('state_changed', { slot: 'text', state: 'ALLOCATING', run_id: 'new-text', error: null, server_ts: 7 });
const textStatus = getSlot('text').status;
assert.equal(textStatus.job, null);
assert.equal(getSlot('text').metrics, null);
receiveEvent('metrics', { slot: 'text', run_id: 'text', server_ts: 8, idle_remaining_seconds: 99 });
receiveEvent('error', { slot: 'text', run_id: 'text', server_ts: 9, error: 'old generation error' });
receiveEvent('state_changed', { slot: 'image', state: 'BUSY', run_id: 'image', server_ts: 8 });
assert.equal(getSlot('text').status, textStatus);
assert.equal(getSlot('text').metrics, null);
assert.equal(current().status.state, 'BUSY');
assert.equal(current().status.slots.image.state, 'BUSY');

receiveEvent('snapshot', { state: 'IDLE', run_id: null, server_ts: 10, metrics: null });
assert.equal(current().status.state, 'IDLE');
assert.equal(getSlot('text').status, null);
""")


def test_gate_ignores_text_lifecycle_and_still_reloads_when_image_is_connected():
    run_node(DOM_STUB + """
import assert from 'node:assert/strict';
const listeners = new Map();
const status = { state: 'ALLOCATING', run_id: 'image', tunnel_state: 'DISCONNECTED',
  system: { driver: 'comfyui' }, server_ts: 1 };
let fetches = 0;
let reloads = 0;
let close;
let closed = false;
globalThis.window = { addEventListener: (type, callback) => { if (type === 'pagehide') close = callback; } };
globalThis.location = { pathname: '/', reload: () => reloads++ };
globalThis.EventSource = class {
  addEventListener(type, callback) { listeners.set(type, callback); }
  close() { closed = true; }
};
globalThis.fetch = async () => {
  fetches++;
  return new Response(JSON.stringify(status));
};
const emit = (type, data) => listeners.get(type)({ data: JSON.stringify(data) });
await import('./app/static/js/gate.js');
await new Promise(setImmediate);
try {
  emit('snapshot', status);
  const rail = elements['gate-rail'];
  const progress = elements['gate-progress'];
  assert.equal(rail.dataset.state, 'ALLOCATING');
  assert.equal(fetches, 1);
  const displayed = progress.children;
  for (const type of ['state_changed', 'download_progress', 'error']) {
    emit(type, { slot: 'text', run_id: 'image', server_ts: 10, state: 'READY', tunnel_state: 'CONNECTED',
      job: { downloads: [] }, error: 'synthetic text error' });
  }
  assert.equal(reloads, 0);
  assert.equal(fetches, 1);
  assert.equal(progress.children, displayed);
  assert.equal(rail.dataset.state, 'ALLOCATING');

  // Older image SSE events omit the slot property.
  emit('state_changed', { run_id: 'image', state: 'READY', tunnel_state: 'CONNECTED', server_ts: 2 });
  assert.equal(reloads, 1);
  assert.equal(fetches, 2);
} finally {
  close({ persisted: false });
}
assert.equal(closed, true);
""")


def test_markdown_renders_untrusted_output_as_inert_text_in_both_renderers():
    run_node(DOM_STUB + r"""
import assert from 'node:assert/strict';
import { incrementalMarkdown, renderMarkdown } from './app/static/js/utils/markdown.js';
const lines = [
  '<script>fixture</script>',
  '<img src="fixture" onerror="fixture">',
  '[blocked](javascript:fixture)',
  '[control-space](java\tscript:fixture)',
  '[blocked](data:text/html,fixture)',
  '![image](https://example.invalid/image.png)',
  '[safe](https://example.invalid/docs)',
  '~~~txt',
  '<img src="code" onerror="fixture">',
  '~~~',
];
const source = lines.join('\n\n');
const scheduled = [];
globalThis.requestAnimationFrame = callback => scheduled.push(callback);
globalThis.cancelAnimationFrame = () => {};
const root = new TestNode('div');
const streamed = incrementalMarkdown(root);
streamed.update(source.slice(0, source.indexOf('script>')), true);
scheduled.shift()();
streamed.update(source, true);
scheduled.shift()();
streamed.update(source, false);
scheduled.shift()();

function allNodes(node) {
  return [node, ...node.children.filter(child => child instanceof TestNode).flatMap(allNodes)];
}
for (const rendered of [renderMarkdown(source), root]) {
  const nodes = allNodes(rendered);
  assert.equal(nodes.some(node => ['script', 'img', 'iframe'].includes(node.tag)), false);
  assert.equal(nodes.some(node => Object.keys(node.attributes).some(key => /^on/i.test(key) || key === 'style')), false);
  const links = nodes.filter(node => node.tag === 'a');
  assert.equal(links.length, 1);
  assert.equal(links[0].attributes.href, 'https://example.invalid/docs');
  assert.match(links[0].attributes.rel, /\bnoopener\b/);
  assert.match(links[0].attributes.rel, /\bnoreferrer\b/);
  for (const sample of [lines[0], lines[1], lines[2], lines[3], lines[4], lines[8]]) {
    assert.ok(rendered.textContent.includes(sample), sample);
  }
  assert.ok(rendered.textContent.includes('[图片: image]'));
}
""")


def test_markdown_linear_time_guards_and_edge_cases():
    run_node(DOM_STUB + r"""
import assert from 'node:assert/strict';
import { performance } from 'node:perf_hooks';
import { renderMarkdown } from './app/static/js/utils/markdown.js';

function allNodes(node) {
  return [node, ...node.children.filter(child => child instanceof TestNode).flatMap(allNodes)];
}

for (const [label, sample] of [
  ['heading-spaces', '# a' + ' '.repeat(2000) + 'x'],
  ['unclosed-emphasis', '*a '.repeat(5000)],
  ['unclosed-brackets', '['.repeat(100000)],
  ['long-backticks', '`' + 'a'.repeat(5000) + '`'],
]) {
  const started = performance.now();
  const tree = renderMarkdown(sample);
  const elapsed = performance.now() - started;
  assert.ok(elapsed < 150, `${label} took ${elapsed.toFixed(2)}ms`);
  assert.ok(tree.textContent.length > 0, label);
}

// Preserve trailing # without preceding whitespace (`# C#`), strip closing `#` after whitespace.
const csharp = renderMarkdown('# C#\n\n## Title ##  \n\n# C#   ');
const headings = allNodes(csharp).filter(node => /^h[1-6]$/.test(node.tag));
assert.deepEqual(headings.map(node => [node.tag, node.textContent]), [
  ['h1', 'C#'],
  ['h2', 'Title'],
  ['h1', 'C#'],
]);

// Single-line backtick inline code fence must not swallow subsequent body text.
const inlineFence = renderMarkdown('```inline```\n\nBody paragraph');
const inlineNodes = allNodes(inlineFence);
assert.equal(inlineNodes.some(node => node.tag === 'pre'), false);
assert.ok(inlineNodes.some(node => node.tag === 'code' && node.textContent === 'inline'));
assert.ok(inlineNodes.some(node => node.tag === 'p' && node.textContent === 'Body paragraph'));

// mailto: links do not get target="_blank", while https: links do.
const links = allNodes(renderMarkdown('[mail](mailto:test@example.invalid) [web](https://example.invalid)'))
  .filter(node => node.tag === 'a');
assert.equal(links.length, 2);
assert.equal(links[0].attributes.href, 'mailto:test@example.invalid');
assert.equal(links[0].attributes.target, undefined);
assert.equal(links[1].attributes.target, '_blank');

// Unclosed code span beyond 4096 chars stays literal text.
const farCode = renderMarkdown('`' + 'a'.repeat(4200) + '`');
assert.equal(allNodes(farCode).some(node => node.tag === 'code'), false);

// Copy button resets label after 1500ms.
const timers = [];
const origSetTimeout = globalThis.setTimeout;
const origClearTimeout = globalThis.clearTimeout;
globalThis.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
globalThis.clearTimeout = () => {};
Object.defineProperty(globalThis, 'navigator', {
  value: { clipboard: { writeText: async () => {} } },
  configurable: true,
});
let clickHandler;
const origAddEventListener = TestNode.prototype.addEventListener;
TestNode.prototype.addEventListener = function (type, handler) {
  if (this.tag === 'button' && type === 'click') clickHandler = handler;
};
try {
  const block = renderMarkdown('```py\nprint(1)\n```');
  const copyBtn = allNodes(block).find(node => node.tag === 'button');
  assert.ok(copyBtn && clickHandler);
  await clickHandler();
  assert.equal(copyBtn.textContent, '已复制');
  assert.equal(timers.at(-1).ms, 1500);
  timers.at(-1).fn();
  assert.equal(copyBtn.textContent, '复制');
} finally {
  TestNode.prototype.addEventListener = origAddEventListener;
  globalThis.setTimeout = origSetTimeout;
  globalThis.clearTimeout = origClearTimeout;
}
""")


def test_gate_reads_uncleaned_endpoints_without_mislabeling_running_image_session():
    run_node(DOM_STUB + """
import assert from 'node:assert/strict';
const listeners = new Map();
let close;
globalThis.window = { addEventListener: (type, callback) => { if (type === 'pagehide') close = callback; } };
globalThis.location = { pathname: '/', reload: () => assert.fail('Unexpected reload during billing warning') };
globalThis.EventSource = class {
  addEventListener(type, callback) { listeners.set(type, callback); }
  close() {}
};
const initial = {
  state: 'READY', run_id: 'img-run', tunnel_state: 'CONNECTED',
  system: { driver: 'comfyui' }, session: { endpoint: 'ep-image-running' },
  billing_warning: true, uncleaned_endpoint: null,
  uncleaned_endpoints: { text: 'ep-text-unclean' },
  orphans: [], server_ts: 1,
};
globalThis.fetch = async () => new Response(JSON.stringify(initial));
const emit = (type, data) => listeners.get(type)({ data: JSON.stringify(data) });
await import('./app/static/js/gate.js');
await new Promise(setImmediate);
try {
  emit('snapshot', initial);
  const info = elements['gate-status'];
  assert.equal(elements['gate-rail'].dataset.state, 'ORPHAN');
  assert.ok(info.textContent.includes('ep-text-unclean'), info.textContent);
  assert.equal(info.textContent.includes('ep-image-running'), false, info.textContent);

  // Also support array-shaped uncleaned_endpoints.
  emit('orphan_alert', {
    server_ts: 2, billing_warning: true, uncleaned_endpoint: null,
    uncleaned_endpoints: ['ep-arr-1', 'ep-arr-2'], orphans: [],
  });
  assert.ok(info.textContent.includes('ep-arr-1 / ep-arr-2'), info.textContent);
  assert.equal(info.textContent.includes('ep-image-running'), false, info.textContent);

  // When no uncleaned endpoint is reported, never fall back to running image session endpoint.
  emit('orphan_alert', {
    server_ts: 3, billing_warning: true, uncleaned_endpoint: null,
    uncleaned_endpoints: {}, orphans: [],
  });
  assert.equal(info.textContent.includes('ep-image-running'), false, info.textContent);
} finally {
  close({ persisted: false });
}
""")


def test_el_blocks_case_insensitive_event_and_style_attributes():
    run_node(DOM_STUB + """
import assert from 'node:assert/strict';
import { el } from './app/static/js/utils/format.js';

for (const bad of ['onclick', 'ONCLICK', 'OnError', 'oNmOuSeOvEr', 'style', 'STYLE', 'Style']) {
  assert.throws(() => el('div', { [bad]: 'alert(1)' }), /DOM listeners and external styles/, bad);
}
const safe = el('div', { CLASS: 'card', 'data-role': 'user' }, 'ok');
assert.equal(safe.className, 'card');
assert.equal(safe.attributes['data-role'], 'user');
""")


def test_api_chat_error_codes_and_stream_network_error_messages():
    run_node(r"""
import assert from 'node:assert/strict';
import { errorMessage, streamChat } from './app/static/js/api.js';

for (const code of [
  'message_not_found', 'text_preset_required', 'invalid_message_role',
  'slot_mismatch', 'invalid_log_stream_for_slot', 'ctx_size_requires_llama_cpp',
  'client_disconnected',
]) {
  assert.match(errorMessage(code), /\p{Script=Han}/u, code);
}

globalThis.fetch = async () => { throw new TypeError('Failed to fetch'); };
await assert.rejects(
  streamChat('/chat/conversations/abc/messages', { content: 'hi' }),
  error => /\p{Script=Han}/u.test(error.message),
);
""")


def test_valid_gguf_path_matches_backend_rules():
    run_node("""
import assert from 'node:assert/strict';
import { validGgufPath } from './app/static/js/utils/url_parser.js';

for (const ok of [
  'gguf/model.gguf',
  'gguf/qwen/Qwen3-8B-Q4_K_M.gguf',
  'gguf/org/repo/model-00001-of-00002.GGUF',
]) assert.equal(validGgufPath(ok), true, ok);

for (const bad of [
  '', 'model.gguf', 'checkpoints/model.gguf', 'gguf/model.bin', 'gguf/.gguf',
  'gguf/.hidden.gguf', 'gguf/../escape.gguf', 'gguf//model.gguf',
  'gguf/a/b/c/too-deep.gguf', 'gguf/sub./model.gguf', 'gguf/sub /model.gguf',
  'gguf/bad:name.gguf', 'gguf/bad\\name.gguf', 'gguf/model.gguf\\n',
]) assert.equal(validGgufPath(bad), false, bad);
""")


def test_chat_message_single_caret_during_thinking_and_monotonic_timer():
    run_node(DOM_STUB + """
import assert from 'node:assert/strict';
const { chatMessage } = await import('./app/static/js/components/chat_message.js');

Object.defineProperty(TestNode.prototype, 'firstElementChild', {
  get() { return this.children.filter(child => child instanceof TestNode)[0]; },
});
const frames = [];
globalThis.requestAnimationFrame = cb => { frames.push(cb); return frames.length; };
globalThis.cancelAnimationFrame = () => {};
let now = 10000;
Object.defineProperty(globalThis, 'performance', { value: { now: () => now }, configurable: true });

function flushAll() {
  while (frames.length) frames.shift()();
}
function findCarets(node) {
  const out = [];
  if (node.className === 'stream-caret') out.push(node);
  for (const child of node.children) if (child instanceof TestNode) out.push(...findCarets(child));
  return out;
}

const msg = chatMessage({ id: 'm1', role: 'assistant', status: 'streaming', content: '', reasoning_content: '' }, {
  canGenerate: () => false, regenerate: () => {}, edit: async () => {},
});
// 1. Streaming before reasoning arrives: caret only in content.
msg.update({ id: 'm1', role: 'assistant', status: 'streaming', content: '', reasoning_content: '', created_at: 1 }, false);
flushAll();
assert.equal(findCarets(msg.root).filter(c => !c.hidden).length, 1);

// 2. Reasoning starts while content is still empty: caret moves to reasoning, cleared in content.
msg.update({ id: 'm1', role: 'assistant', status: 'streaming', content: '', reasoning_content: 'step 1', created_at: 1 }, false);
flushAll();
assert.equal(findCarets(msg.root).filter(c => !c.hidden).length, 1);

// 3. Monotonic timer ignores wildly skewed server created_at (= 1).
now = 13200;
msg.tick();
const thinkDetails = msg.root.children[1].children[0];
const timerNode = thinkDetails.children[0].children[2];
assert.equal(timerNode.textContent, '3s');

// 4. Content starts streaming: caret moves to content, cleared in reasoning.
now = 14800;
msg.update({ id: 'm1', role: 'assistant', status: 'streaming', content: 'answer', reasoning_content: 'step 1', created_at: 1 }, false);
flushAll();
assert.equal(findCarets(msg.root).filter(c => !c.hidden).length, 1);
assert.equal(timerNode.textContent, '5s');

// 5. Done: zero visible carets.
msg.update({ id: 'm1', role: 'assistant', status: 'completed', content: 'answer', reasoning_content: 'step 1', created_at: 1 }, true);
flushAll();
assert.equal(findCarets(msg.root).filter(c => !c.hidden).length, 0);
""")


def test_login_provider_modes_and_fallback_interactions():
    run_node("""
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const source = readFileSync('./app/static/js/login.js', 'utf8');
const statuses = (local, oidc) => ({
  local: { enabled: local }, oidc: { enabled: oidc, display_name: 'Offline SSO' },
});
const cases = [
  ['dual', statuses(true, true), { oidc: true, local: true, form: false, toggle: true }],
  ['oidc-only', statuses(false, true), { oidc: true, local: false, form: false, toggle: false }],
  ['local-only', statuses(true, false), { oidc: false, local: true, form: true, toggle: false }],
  ['degraded-local', null, { oidc: false, local: true, form: true, toggle: false }],
  ['unavailable', statuses(false, false), { oidc: false, local: false, form: false, toggle: false }],
];
const errorCases = [
  ['oidc_access_denied', 'info', '已取消登录授权', false],
  ['oidc_forbidden', 'error', '没有此控制台的访问权限', false],
  ['oidc_state_invalid', 'error', '登录状态无效', false],
  ['oidc_state_expired', 'error', '登录授权已超时', false],
  ['oidc_callback_invalid', 'error', '认证回调参数无效', false],
  ['oidc_invalid_token', 'error', '身份校验未通过', false],
  ['oidc_token_exchange_failed', 'error', '向 Offline SSO 验证登录凭据失败', true],
  ['oidc_userinfo_failed', 'error', '获取 Offline SSO 账号信息失败', true],
  ['oidc_discovery_failed', 'error', 'Offline SSO 服务暂不可用', true],
  ['oidc_jwks_failed', 'error', 'Offline SSO 密钥校验服务暂不可用', true],
  ['oidc_provider_error', 'error', 'Offline SSO 返回认证错误', true],
  ['oidc_disabled', 'info', '当前未启用 Offline SSO 登录', true],
  ['oidc_rate_limited', 'error', '登录请求过于频繁', false],
  ['toString', 'error', '统一登录未能完成', false],
];

async function mount(data, query = {}) {
  const nodes = new Map();
  const providersCalls = [];
  const historyCalls = [];
  const loadingBannerHidden = [];
  const timers = new Map();
  let timerId = 0;
  const body = {};
  const windowEvents = new Map();
  const document = {
    body, activeElement: body,
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, {
        dataset: {}, attributes: new Map(), listeners: new Map(), hidden: true,
        querySelector: () => document.getElementById('submit-button'),
        setAttribute(key, value) { this.attributes.set(key, value); },
        removeAttribute(key) { this.attributes.delete(key); },
        addEventListener(type, listener) { this.listeners.set(type, listener); },
        focus() { document.activeElement = this; },
      });
      return nodes.get(id);
    },
  };
  const { getElementById: get } = document;
  const location = {
    origin: 'https://console.example.test', pathname: '/_colab/login', hash: '#keep',
    search: '?' + new URLSearchParams(query),
  };
  const history = { state: { marker: true }, replaceState(...args) { historyCalls.push(args); } };
  let response = data;
  runInNewContext(source, {
    document, location, history, URL, URLSearchParams, AbortController,
    setTimeout(callback, delay) { timers.set(++timerId, { callback, delay }); return timerId; },
    clearTimeout(id) { timers.delete(id); },
    window: { addEventListener(type, listener) { windowEvents.set(type, listener); } },
    fetch: async (url, options) => {
      providersCalls.push(url);
      loadingBannerHidden.push(get('auth-banner').hidden);
      assert.equal(options.credentials, 'same-origin');
      assert.equal(options.cache, 'no-store');
      return { ok: response !== null, json: async () => response };
    },
  });
  await new Promise(setImmediate);
  return { get, document, providersCalls, historyCalls, history, windowEvents, timers, loadingBannerHidden,
           setResponse(value) { response = value; } };
}

for (const [mode, data, visibility] of cases) {
  const view = await mount(data);
  const { get, document } = view;
  assert.deepEqual(view.providersCalls, ['/_colab/api/auth/providers']);
  assert.equal(get('login-card').dataset.mode, mode);
  assert.equal(get('providers-skeleton').hidden, true);
  assert.equal(get('oidc-section').hidden, !visibility.oidc);
  assert.equal(get('local-section').hidden, !visibility.local);
  assert.equal(get('login-form').hidden, !visibility.form);
  assert.equal(get('local-toggle').hidden, !visibility.toggle);
  assert.equal(get('providers-fallback').hidden, mode !== 'degraded-local');
  assert.equal(get('entry-unavailable').hidden, mode !== 'unavailable');
  if (mode === 'local-only') assert.equal(document.activeElement, get('password'));
  if (mode === 'dual') {
    get('local-toggle').listeners.get('click')();
    assert.equal(get('local-toggle').attributes.get('aria-expanded'), 'true');
    assert.equal(get('login-form').hidden, false);
    assert.equal(document.activeElement, get('password'));
    const oidc = get('oidc-login');
    let prevented = false;
    const click = { button: 0, preventDefault() { prevented = true; } };
    oidc.listeners.get('click')(click);
    assert.equal(oidc.attributes.get('aria-busy'), 'true');
    assert.equal(get('oidc-label').textContent, '正在跳转至 Offline SSO…');
    oidc.listeners.get('click')(click);
    assert.equal(prevented, true);
    view.windowEvents.get('pageshow')();
    assert.equal(oidc.attributes.has('aria-busy'), false);
    assert.equal(get('oidc-label').textContent, '使用 Offline SSO 登录');
    assert.equal(view.timers.size, 0);

    oidc.listeners.get('click')(click);
    assert.equal(view.timers.size, 1);
    const [{ callback, delay }] = view.timers.values();
    assert.equal(delay, 15000);
    callback();
    assert.equal(oidc.attributes.has('aria-disabled'), false);
    assert.equal(oidc.attributes.has('aria-busy'), false);
    assert.equal(get('oidc-spinner').hidden, true);
    assert.equal(get('oidc-label').textContent, '使用 Offline SSO 登录');
  }
  if (mode === 'degraded-local' || mode === 'unavailable') {
    view.setResponse(statuses(true, true));
    const retry = mode === 'degraded-local' ? 'providers-retry' : 'unavailable-retry';
    await get(retry).listeners.get('click')();
    assert.equal(get('login-card').dataset.mode, 'dual');
    assert.equal(document.activeElement, get('oidc-login'));
    assert.equal(view.providersCalls.length, 2);
  }
}

for (const [data, control] of [
  [statuses(false, true), 'oidc-login'], [statuses(true, false), 'password'],
  [null, 'providers-retry'], [statuses(false, false), 'unavailable-retry'],
]) {
  const view = await mount(null, { error: 'oidc_discovery_failed' });
  const { get, document } = view;
  assert.equal(get('auth-banner').hidden, false);
  view.setResponse(data);
  get('providers-retry').focus();
  const pending = get('providers-retry').listeners.get('click')();
  assert.equal(get('providers-skeleton').hidden, false);
  assert.equal(get('auth-banner').hidden, true);
  await pending;
  assert.equal(get('auth-banner').hidden, false);
  assert.equal(document.activeElement, get(control));
}

for (const [error, kind, message, suggestLocal] of errorCases) {
  const next = '/?tab=gallery';
  const { get, history, historyCalls, loadingBannerHidden } = await mount(statuses(true, true), {
    error, next, error_description: '<script>offline-secret</script>', code: 'offline-secret',
  });
  assert.deepEqual(loadingBannerHidden, [true]);
  assert.equal(get('auth-banner').hidden, false);
  assert.equal(get('auth-banner').dataset.kind, kind);
  assert.equal(get('auth-banner-message').attributes.get('role'), kind === 'error' ? 'alert' : 'status');
  assert.ok(get('auth-banner-message').textContent.includes(message), error);
  assert.ok(!get('auth-banner-message').textContent.includes('offline-secret'));
  assert.equal(get('auth-banner-local').hidden, !suggestLocal);
  assert.deepEqual(historyCalls, [[history.state, '', '/_colab/login?' + new URLSearchParams({ next }) + '#keep']]);
  const href = new URL(get('oidc-login').href, 'https://console.example.test');
  assert.equal(href.pathname, '/_colab/api/auth/oidc/login');
  assert.equal(href.searchParams.get('next'), next);
  if (suggestLocal) {
    get('auth-banner-local').listeners.get('click')();
    assert.equal(get('login-form').hidden, false);
    assert.equal(get('auth-banner-local').hidden, true);
  }
}
for (const next of ['//evil.com', '/_colab/login', '/_colab/api/auth/oidc/login']) {
  const view = await mount(statuses(false, true), { next, error_description: 'offline-secret' });
  assert.equal(view.historyCalls[0][2], '/_colab/login#keep');
  assert.equal(new URL(view.get('oidc-login').href, 'https://console.example.test').searchParams.get('next'), '/_colab/');
}
""")


def test_system_view_displays_current_account_and_login_method():
    run_node(DOM_STUB + """
import assert from 'node:assert/strict';
const { systemView } = await import('./app/static/js/components/system_view.js');

globalThis.localStorage = { getItem: () => null };
TestNode.prototype.setAttribute = function(key, value) {
  this.attributes[key] = value;
  if (key === 'hidden') this.hidden = true;
};
function* nodes(root) {
  yield root;
  for (const child of root.children) if (child instanceof TestNode) yield* nodes(child);
}
const findUser = root => [...nodes(root)].find(node => node.className === 'pill system-user');

for (const [authMethod, label] of [['oidc', '· OIDC'], ['local', '· 本地'], ['unknown', '']]) {
  const username = '<b>Offline & account</b>';
  globalThis.fetch = async url => {
    assert.ok(['/_colab/api/auth/me', '/_colab/api/colab-auth/status'].includes(url));
    const data = url.endsWith('/auth/me') ? { username, auth_method: authMethod } : {};
    return new Response(JSON.stringify(data));
  };
  const view = systemView(() => {});
  const user = findUser(view.root);
  assert.equal(user.hidden, true);
  await new Promise(setImmediate);
  assert.equal(user.hidden, false);
  assert.equal(user.title, username);
  assert.equal(user.children[0].textContent, username);
  assert.equal(user.children[1].textContent, label);
  assert.equal(user.children[1].hidden, !label);
  view.dispose();
}

for (const outcome of ['invalid', 'unauthorized', 'disposed']) {
  globalThis.fetch = async url => {
    const auth = url.endsWith('/auth/me');
    const data = auth && outcome === 'disposed' ? { username: 'late response', auth_method: 'oidc' } : {};
    return new Response(JSON.stringify(data), { status: auth && outcome === 'unauthorized' ? 401 : 200 });
  };
  const view = systemView(() => {});
  if (outcome === 'disposed') view.dispose();
  await new Promise(setImmediate);
  assert.equal(findUser(view.root).hidden, true);
  view.dispose();
}
""")
