import { api } from './api.js';
import { connectEvents } from './sse.js';
import { current, receiveEvent, setConnection, setStatus, subscribe, update } from './store.js';
import { button, el, heading, provisioning, running, statusLabel } from './utils/format.js';
import { bootPipeline } from './components/boot_pipeline.js';
import { galleryView } from './components/gallery_view.js';
import { launchPad } from './components/launch_pad.js';
import { logTerminal } from './components/log_terminal.js';
import { orphanBanner } from './components/orphan_banner.js';
import { presetsView } from './components/presets_view.js';
import { runtimeBento, stoppingView } from './components/runtime_bento.js';
import { systemView } from './components/system_view.js';
import { telemetryBar } from './components/telemetry_bar.js';
import { withButton } from './components/toast.js';

const NAV = { dashboard: '暗房遥测控制台', gallery: '离线画廊', presets: '启动预设', system: '系统设置' };
const root = document.getElementById('main-content');
const terminal = logTerminal();
const orphans = orphanBanner(document.getElementById('orphans'), refreshStatus);
const telemetry = telemetryBar(document.getElementById('telemetry'), document.getElementById('power-rail'), refreshStatus);
let view;
let viewKey;
let route;
let requested;
let bootRefresh;
let statusRequest;
let statusQueued = false;
let statusFailure;
let presetFailure;
let latestRequest = 0;

function currentRoute() {
  const key = location.hash.slice(1);
  return Object.hasOwn(NAV, key) ? key : 'dashboard';
}

function syncNav() {
  for (const anchor of document.querySelectorAll('.subnav a')) {
    if (anchor.hash === '#' + route) anchor.setAttribute('aria-current', 'page');
    else anchor.removeAttribute('aria-current');
  }
}

function title(snapshot) {
  const status = snapshot.status;
  const parts = [NAV[route]];
  if (status) parts.push(statusLabel(status.state) + (status.session?.gpu ? ' · ' + status.session.gpu : ''));
  parts.push('my-colab');
  const text = parts.join(' / ');
  if (document.title !== text) document.title = text;
}

function handleSaved(preset) {
  const items = current().presets ?? [];
  update({ presets: items.some(item => item.id === preset.id) ?
    items.map(item => item.id === preset.id ? preset : item) : [...items, preset] }, 'presets');
}

function handlePresetDeleted(id) {
  update({ presets: current().presets.filter(preset => preset.id !== id) }, 'presets');
}

function handleOutputsDeleted(ids) {
  update({ latest: current().latest.filter(item => !ids.includes(item.id)) }, 'outputs');
  void loadLatest();
}

function errorView(title, message, action) {
  return {
    root: el('div', {}, heading(title), el('section', { class: 'card empty' }, el('p', {}, message),
      button('重试', event => withButton(event, action), { glyph: 'refresh' }))),
  };
}

function onStart(result, request) {
  const existing = current().status;
  requested = { id: result.run_id, request, pending: true, acceptMismatchAt: performance.now() + 8000 };
  try { sessionStorage.setItem('my-colab-boot', JSON.stringify(requested)); } catch { /* Optional history across reloads. */ }
  if (existing?.run_id === result.run_id &&
      (!['IDLE', 'ERROR'].includes(existing.state) || !existing.session || existing.session.stopped_at)) {
    requested.pending = false;
    return;
  }
  if (existing) {
    setStatus({
      ...existing, run_id: result.run_id, state: 'ALLOCATING', error: null, job: null, watchdog: null,
      session: null, metrics: null,
    });
  }
}

function createView(key, snapshot) {
  if (key === 'gallery') return galleryView(handleOutputsDeleted);
  if (key === 'presets') return presetsView({ onSave: handleSaved, onDelete: handlePresetDeleted });
  if (key === 'system') return systemView(refreshStatus);
  if (key === 'boot') {
    const component = bootPipeline(refreshStatus, terminal);
    return { root: component.root, mount: terminal.load, render: state => component.render(state.status, requestFor(state.status)) };
  }
  if (key === 'runtime') return runtimeBento(terminal, refreshStatus, handleOutputsDeleted);
  if (key === 'stopping') return { root: stoppingView() };
  if (key === 'launch') {
    const component = launchPad({ presets: snapshot.presets, refreshStatus, onStart });
    return { root: component.root, render: state => component.render(state.status) };
  }
  if (key === 'presets-error') return errorView(NAV[route], presetFailure, loadPresets);
  if (key === 'connection-error') return errorView(NAV[route], statusFailure, refreshStatus);
  return { root: el('div', {}, heading(NAV[route]),
    el('div', { class: 'skeleton loading-panel', role: 'status' }, el('span', { class: 'sr-only' }, '正在加载'))) };
}

function requestFor(status) {
  if (requested?.id === status.run_id) return requested.request;
  try {
    const saved = JSON.parse(sessionStorage.getItem('my-colab-boot'));
    if (saved?.id === status.run_id) return saved.request;
  } catch { /* Optional history across reloads. */ }
  return null;
}

function render(snapshot, type) {
  if (!route) return;
  const status = snapshot.status;
  title(snapshot);
  telemetry.render(status);
  orphans(status);
  terminal.run(status?.run_id);
  let key = route;
  if (route === 'dashboard') {
    if (!status) key = statusFailure ? 'connection-error' : 'loading';
    else if (running.has(status.state)) key = 'runtime';
    else if (provisioning.has(status.state)) key = 'boot';
    else if (status.state === 'STOPPING') key = 'stopping';
    else if (!snapshot.presets) key = presetFailure ? 'presets-error' : 'loading';
    else key = 'launch';
  } else if (route === 'presets' && !snapshot.presets && presetFailure) key = 'presets-error';

  if (viewKey !== key || (key === 'launch' && type === 'presets')) {
    view?.dispose?.();
    view = createView(key, snapshot);
    viewKey = key;
    root.replaceChildren(view.root);
    view.mount?.();
  }
  view.render?.(key === 'presets' ? snapshot.presets : snapshot);
  if (key === 'gallery' && type === 'artifact_created') {
    view.newArtifact();
  }
}

function acceptStatus(status) {
  const previous = current().status;
  if (previous?.server_ts > status.server_ts) return;
  if (requested?.pending && ['IDLE', 'ERROR'].includes(status.state)) {
    if (status.run_id === requested.id && status.session && !status.session.stopped_at) {
      status = { ...status, state: 'ALLOCATING', error: null };
    } else if (status.run_id !== requested.id && performance.now() < requested.acceptMismatchAt) {
      return;
    } else requested.pending = false;
  } else if (requested?.id === status.run_id && !['IDLE', 'ERROR'].includes(status.state)) {
    requested.pending = false;
  }
  statusFailure = null;
  setStatus(status);
}

async function refreshStatus() {
  if (statusRequest) {
    statusQueued = true;
    return statusRequest;
  }
  statusRequest = (async () => {
    do {
      statusQueued = false;
      try { acceptStatus(await api('/status')); }
      catch (error) {
        statusFailure = error.message;
        if (!current().status) render(current());
      }
    } while (statusQueued);
  })();
  try { await statusRequest; }
  finally { statusRequest = null; }
}

async function loadPresets() {
  presetFailure = null;
  try {
    const result = await api('/presets');
    update({ presets: result.presets }, 'presets');
  } catch (error) {
    presetFailure = error.message;
    render(current());
  }
}

async function loadLatest() {
  const sequence = ++latestRequest;
  const previous = new Set(current().latest.map(item => item.id));
  try {
    const response = await api('/outputs?limit=6');
    if (sequence !== latestRequest) return;
    const arrivals = current().latest.filter(item => !previous.has(item.id));
    const combined = new Map([...response.items, ...arrivals].map(item => [item.id, item]));
    update({ latest: [...combined.values()].sort((a, b) => b.created_at - a.created_at).slice(0, 6) }, 'outputs');
  } catch {
    // Artifact events continue to populate the strip when REST is temporarily unavailable.
  }
}

function handleEvent(type, data) {
  if (type === 'snapshot') acceptStatus(data);
  else if (type === 'log_chunk') terminal.ingest(data);
  else {
    if (requested && type === 'state_changed' && data.run_id === requested.id) requested.pending = false;
    receiveEvent(type, data);
    if (type === 'state_changed' || type === 'orphan_alert') void refreshStatus();
  }
}

function onRouteChange(focus = false) {
  if (route === currentRoute()) return;
  if (viewKey === 'loading' || viewKey === 'presets-error') viewKey = undefined;
  route = currentRoute();
  syncNav();
  render(current());
  if (focus) {
    root.scrollIntoView({ block: 'start' });
    root.focus({ preventScroll: true });
  }
}

function tick() {
  telemetry.tick();
  if (viewKey === 'runtime') view.tick();
  if (provisioning.has(current().status?.state) && performance.now() - (bootRefresh ?? -Infinity) >= 3000) {
    bootRefresh = performance.now();
    void refreshStatus();
  }
}

document.querySelector('.skip-link').addEventListener('click', event => {
  event.preventDefault();
  root.focus();
});
window.addEventListener('hashchange', () => onRouteChange(true));
const unsubscribe = subscribe(render);
onRouteChange();
const stopEvents = connectEvents({
  event: handleEvent,
  connection(state) {
    if (state === 'live' && current().disconnectedAt !== null) void loadLatest();
    setConnection(state);
  },
  poll: () => { if (terminal.root.isConnected) void terminal.load(); },
});
const heartbeat = setInterval(tick, 1000);
void refreshStatus();
void loadPresets();
void loadLatest();
window.addEventListener('pagehide', event => {
  if (event.persisted) return;
  unsubscribe();
  stopEvents();
  clearInterval(heartbeat);
  view?.dispose?.();
});
