import { api, fetchPresets } from './api.js';
import { activeChat } from './chat_stream.js';
import { connectEvents } from './sse.js';
import { current, getSlot, patchSlotStatus, receiveEvent, setConnection, setStatus, SLOT_NAMES, subscribe, update } from './store.js';
import { button, el, heading, icon, provisioning, running, statusLabel } from './utils/format.js';
import { bootPipeline } from './components/boot_pipeline.js';
import { chatView } from './components/chat_view.js';
import { galleryView } from './components/gallery_view.js';
import { launchPad } from './components/launch_pad.js';
import { logTerminal } from './components/log_terminal.js';
import { orphanBanner } from './components/orphan_banner.js';
import { presetsView } from './components/presets_view.js';
import { runtimeBento, stoppingView, textRuntimeBento } from './components/runtime_bento.js';
import { slotDeck } from './components/slot_deck.js';
import { systemView } from './components/system_view.js';
import { SLOT_LABEL, telemetryBar } from './components/telemetry_bar.js';
import { withButton } from './components/toast.js';

const NAV = { dashboard: '暗房遥测控制台', chat: '文本对话', gallery: '离线画廊', presets: '启动预设', system: '系统设置' };
const root = document.getElementById('main-content');
const terminals = { image: logTerminal('image'), text: logTerminal('text') };
const drafts = { image: {}, text: {} };
const requests = new Map();
const orphans = orphanBanner(document.getElementById('orphans'), refreshStatus);
const telemetry = telemetryBar(document.getElementById('telemetry'), document.getElementById('power-rail'), refreshStatus);
const navLive = document.querySelector('.nav-live-dot');
let view;
let viewKey;
let route;
let bootRefresh;
let statusRequest;
let statusQueued = false;
let statusFailure;
let presetFailure;
let latestRequest = 0;

function currentRoute() {
  const [key, query] = location.hash.slice(1).split('?', 2);
  const params = new URLSearchParams(query);
  return { key: Object.hasOwn(NAV, key) ? key : 'dashboard',
    slot: params.get('slot') === 'text' ? 'text' : 'image', id: params.get('id') || null };
}

function syncNav() {
  for (const anchor of document.querySelectorAll('.subnav a')) {
    if (anchor.hash === '#' + route.key) anchor.setAttribute('aria-current', 'page');
    else anchor.removeAttribute('aria-current');
  }
}

function title() {
  const status = getSlot(route.key === 'chat' ? 'text' : route.slot).status;
  const parts = [NAV[route.key]];
  if (status) parts.push(statusLabel(status.state) + (status.session?.gpu ? ' · ' + status.session.gpu : ''));
  const text = [...parts, 'my-colab'].join(' / ');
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

function errorView(message, action) {
  return { root: el('section', { class: 'card empty' }, el('p', {}, message),
    button('重试', event => withButton(event, action), { glyph: 'refresh' })) };
}

function loading() {
  return { root: el('div', { class: 'skeleton loading-panel', role: 'status' },
    el('span', { class: 'sr-only' }, '正在加载')) };
}

function onStart(slot, result, request) {
  const existing = getSlot(slot).status;
  const pending = existing?.run_id !== result.run_id;
  const saved = { id: result.run_id, request, pending, until: performance.now() + 8000 };
  requests.set(slot, saved);
  try { sessionStorage.setItem('my-colab-boot-' + slot, JSON.stringify(saved)); } catch { /* Optional history across reloads. */ }
  if (pending && existing) {
    patchSlotStatus(slot, {
      state: 'ALLOCATING', run_id: result.run_id, error: null, tunnel_state: 'DISCONNECTED',
      ...(slot === 'image' ? { model_downloads: [], downloads_supported: null, vm_disk: null } : {}),
    });
  }
}

function requestFor(slot, status) {
  const requested = requests.get(slot);
  if (requested?.id === status.run_id) return requested.request;
  try {
    const saved = JSON.parse(sessionStorage.getItem('my-colab-boot-' + slot) ||
      (slot === 'image' ? sessionStorage.getItem('my-colab-boot') : null));
    if (saved?.id === status.run_id) return saved.request;
  } catch { /* Optional history across reloads. */ }
  return null;
}

function dashboard() {
  const deck = slotDeck(refreshStatus);
  const marker = el('strong');
  const bar = el('div', { class: 'slot-stage-bar' }, marker);
  const host = el('div');
  const container = el('div', {}, heading(NAV.dashboard), deck.root, deck.panel);
  deck.panel.append(bar, host);
  let stage;
  let stageKey;
  let previousPresets;

  function create(key, slot, snapshot) {
    const terminal = terminals[slot];
    if (key === 'boot') {
      const component = bootPipeline(refreshStatus, terminal, slot);
      return { root: component.root, mount: terminal.load,
        render: () => component.render(getSlot(slot).status, requestFor(slot, getSlot(slot).status)) };
    }
    if (key === 'runtime') {
      return slot === 'text' ? textRuntimeBento(terminal, refreshStatus) : runtimeBento(terminal, refreshStatus, handleOutputsDeleted);
    }
    if (key === 'launch' || key === 'stopping') {
      const log = el('details', { class: 'card section-card log-details' }, el('summary', {}, icon('terminal'), ' 运行日志'), terminal.root);
      log.addEventListener('toggle', () => { if (log.open) void terminal.load(); });
      if (key === 'stopping') return { root: el('div', { class: 'stack' }, stoppingView(slot), log) };
      const component = launchPad({ presets: snapshot.presets, refreshStatus, onStart, slot, draft: drafts[slot] });
      return { ...component, root: el('div', { class: 'stack' }, component.root, log),
        render: () => component.render(getSlot(slot).status) };
    }
    if (key === 'presets-error') return errorView(presetFailure, loadPresets);
    if (key === 'connection-error') return errorView(statusFailure, refreshStatus);
    return loading();
  }

  return {
    root: container,
    render(snapshot) {
      const slot = route.slot;
      const { status } = getSlot(slot);
      deck.render(slot);
      marker.textContent = SLOT_LABEL[slot] + '槽位';
      let key;
      if (!status) key = statusFailure ? 'connection-error' : 'loading';
      else if (running.has(status.state)) key = 'runtime';
      else if (provisioning.has(status.state)) key = 'boot';
      else if (status.state === 'STOPPING') key = 'stopping';
      else if (!snapshot.presets) key = presetFailure ? 'presets-error' : 'loading';
      else key = 'launch';
      if (stageKey !== slot + key || (key === 'launch' && previousPresets !== snapshot.presets)) {
        stage?.dispose?.();
        stage = create(key, slot, snapshot);
        stageKey = slot + key;
        previousPresets = snapshot.presets;
        host.replaceChildren(stage.root);
        stage.mount?.();
      }
      stage.render?.(snapshot);
    },
    tick() { stage?.tick?.(); },
    dispose() { stage?.dispose?.(); },
  };
}

function createView(key) {
  if (key === 'dashboard') return dashboard();
  if (key === 'chat') return chatView({ refreshStatus, onStart });
  if (key === 'gallery') return galleryView(handleOutputsDeleted);
  if (key === 'presets') return presetsView({ onSave: handleSaved, onDelete: handlePresetDeleted });
  if (key === 'system') return systemView(refreshStatus);
  return errorView(presetFailure, loadPresets);
}

function render(snapshot, type) {
  if (!route) return;
  title();
  telemetry.render(snapshot.status);
  orphans(snapshot.status);
  navLive.hidden = !running.has(getSlot('text').status?.state);
  for (const name of SLOT_NAMES) terminals[name].run(getSlot(name).status?.run_id);

  const key = route.key === 'presets' && !snapshot.presets && presetFailure ? 'presets-error' : route.key;
  if (viewKey !== key) {
    view?.dispose?.();
    view = createView(key);
    viewKey = key;
    root.replaceChildren(view.root);
    view.mount?.();
    if (key === 'chat') view.select(route.id);
  }
  view.render?.(key === 'presets' ? snapshot.presets : snapshot);
  if (key === 'gallery' && type === 'artifact_created') view.newArtifact();
}

function acceptStatus(status) {
  if (current().status?.server_ts > status.server_ts) return;
  if (status.slots) {
    const slots = { ...status.slots };
    for (const name of SLOT_NAMES) {
      const request = requests.get(name);
      if (!request?.pending) continue;
      const value = slots[name];
      if (value?.run_id !== request.id && performance.now() < request.until) {
        slots[name] = getSlot(name).status ?? value;
      } else request.pending = false;
    }
    status = { ...status, slots };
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
    const result = await fetchPresets();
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
  else if (type === 'log_chunk') {
    if (data.stream === 'control' && !data.slot) for (const terminal of Object.values(terminals)) terminal.ingest(data);
    else terminals[data.slot ?? 'image']?.ingest(data);
  } else {
    const request = requests.get(data.slot ?? 'image');
    if (type === 'state_changed' && request?.pending) {
      if (data.run_id === request.id) request.pending = false;
      else return;
    }
    receiveEvent(type, data);
    if (type === 'state_changed' || type === 'orphan_alert') void refreshStatus();
  }
}

function onRouteChange(focus = false) {
  const next = currentRoute();
  if (route?.key === next.key && route.slot === next.slot && route.id === next.id) return;
  const distinctView = route?.key !== next.key;
  route = next;
  if (next.key === 'chat') document.body.dataset.view = 'chat';
  else delete document.body.dataset.view;
  telemetry.close();
  syncNav();
  if (viewKey === 'chat' && next.key === 'chat') view.select(next.id);
  render(current());
  if (focus && distinctView) {
    if (next.key !== 'chat') root.scrollIntoView({ block: 'start' });
    root.focus({ preventScroll: true });
  }
}

function tick() {
  telemetry.tick();
  view?.tick?.();
  if (activeChat()) navLive.hidden = false;
  if (SLOT_NAMES.some(name => provisioning.has(getSlot(name).status?.state)) &&
      performance.now() - (bootRefresh ?? -Infinity) >= 3000) {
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
  poll: () => {
    for (const terminal of Object.values(terminals)) if (terminal.root.isConnected) void terminal.load();
  },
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
