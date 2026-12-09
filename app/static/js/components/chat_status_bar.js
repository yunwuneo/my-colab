import { chatStatus, errorMessage, reconnectSlot, startSlot } from '../api.js';
import { activeChat } from '../chat_stream.js';
import { current, getSlot, idleRemaining, isStale } from '../store.js';
import { button, clock, el, hasBillingWarning, icon, mibToGib, numberText, provisioning, running, statusPill } from '../utils/format.js';
import { armCancel, confirmSlotStop, extendIdle, slotLink } from './telemetry_bar.js';
import { withButton } from './toast.js';

export function canStartText(preset) {
  const status = current().status;
  const text = getSlot('text').status;
  return Boolean(preset && ['IDLE', 'ERROR'].includes(text?.state) && !hasBillingWarning(status) &&
    !['MISSING', 'EXPIRED'].includes(status?.auth_state) &&
    !preset.requires_tokens?.some(token => !preset.tokens_configured?.[token]));
}

export async function startText(request, onStart, refresh) {
  const result = await startSlot('text', request);
  onStart('text', result, request);
  void refresh();
  return result;
}

export function chatStatusBar({ openSidebar, openSettings, refresh, onStart, onCancel, changed }) {
  const sidebar = button('打开对话栏', openSidebar, { glyph: 'sidebar', iconOnly: true, kind: 'btn-quiet chat-sidebar-trigger' });
  sidebar.setAttribute('aria-controls', 'chat-sidebar');
  sidebar.setAttribute('aria-expanded', 'false');
  const settings = button('参数', openSettings, { glyph: 'settings', kind: 'btn-small btn-quiet' });
  const details = el('div', { class: 'chat-status-details' });
  const controls = el('div', { class: 'actions chat-status-actions' });
  const root = el('header', { class: 'chat-status', 'data-slot': 'text' }, sidebar, details, controls, settings);
  const preset = el('select', { 'aria-label': '文本预设' });
  const gpu = el('select', { 'aria-label': 'GPU' });
  const timer = el('span', { class: 'num' });
  const stats = el('span', { class: 'num dim chat-status-stats' });
  const offlineHint = el('span', { class: 'dim chat-status-hint' });
  const progress = el('progress', { max: 100, 'aria-label': '文本模型下载进度' });
  const launch = button('启动', event => withButton(event, async () => {
    await startText(request(), onStart, refresh);
  }), { kind: 'btn-small btn-text', glyph: 'play' });
  let presets = [];
  let source;
  let controlsKey;
  let detailKey;
  let telemetryKey;
  let server;
  let lastRefresh = -Infinity;
  let pending = false;
  let disposed = false;

  function selected() { return presets.find(item => item.id === preset.value); }
  function request() { return { preset_id: preset.value, ...(gpu.value ? { gpu: gpu.value } : {}) }; }
  function setGpu() {
    const next = selected();
    gpu.replaceChildren(el('option', { value: '' }, 'GPU 自动'),
      ...(next?.gpu_candidates ?? []).map(value => el('option', { value }, value)));
  }
  preset.addEventListener('change', () => { setGpu(); changed(); });

  function ready() {
    const status = getSlot('text').status;
    return running.has(status?.state) && status.tunnel_state === 'CONNECTED' && server?.service_ready !== false;
  }
  function remoteGeneration() {
    const { status, metrics } = getSlot('text');
    if (server && running.has(status?.state)) return server.active_generation;
    return metrics?.active_conversation_id && status?.state === 'BUSY' ?
      { conversation_id: metrics.active_conversation_id } : null;
  }

  async function read(force = false) {
    if (pending || disposed || (!force && performance.now() - lastRefresh < 3000)) return;
    pending = true;
    const requestedKey = telemetryKey;
    lastRefresh = performance.now();
    try {
      const next = await chatStatus();
      if (disposed || requestedKey !== telemetryKey) return;
      const didChange = [server?.service_ready, server?.active_generation?.message_id].join(':') !==
        [next.service_ready, next.active_generation?.message_id].join(':');
      server = next;
      if (didChange) changed();
    } catch { /* The slot snapshot still reflects tunnel and lifecycle state. */ }
    finally {
      pending = false;
      if (requestedKey !== telemetryKey) lastRefresh = -Infinity;
    }
  }

  function render(reply, waiting, canConfigure = true) {
    const { status, metrics } = getSlot('text');
    const state = status?.state;
    const key = [status?.run_id, state, status?.tunnel_state].join(':');
    if (telemetryKey !== key) {
      telemetryKey = key;
      server = null;
      void read(true);
    }
    const all = current().presets;
    if (source !== all) {
      source = all;
      const old = preset.value || status?.default_preset_id;
      presets = (all ?? []).filter(item => item.driver === 'llama_cpp');
      preset.replaceChildren(...presets.map(item => el('option', { value: item.id }, item.name)));
      if (presets.some(item => item.id === old)) preset.value = old;
      setGpu();
    }
    const provisioningNow = provisioning.has(state);
    const on = running.has(state);
    const phase = provisioningNow ? 'boot' : on ? 'ready' : state === 'STOPPING' ? 'stopping' : 'offline';
    root.dataset.phase = phase;
    const actionsKey = phase + ':' + status?.run_id + ':' + status?.tunnel_state;
    if (actionsKey !== controlsKey) {
      controlsKey = actionsKey;
      controls.replaceChildren();
      if (phase === 'offline') controls.append(preset, gpu, launch);
      if (phase === 'boot') controls.append(
        el('a', { class: 'btn btn-small', href: slotLink('text') }, icon('terminal'), '查看日志'),
        armCancel(async () => { onCancel(); await refresh(); }, '取消启动', 'text'));
      if (phase === 'ready') {
        if (status.tunnel_state !== 'CONNECTED') controls.append(button('重连 SSH', event => withButton(event, async () => {
          await reconnectSlot('text');
          await refresh();
        }), { kind: 'btn-small', glyph: 'refresh' }));
        controls.append(button('+10m', event => withButton(event, () => extendIdle('text')), { kind: 'btn-small num', glyph: 'plus' }),
          button('停止', () => confirmSlotStop('text', refresh), { kind: 'btn-small btn-stop', glyph: 'stop' }));
      }
    }
    launch.disabled = Boolean(waiting) || !canStartText(selected());
    preset.disabled = gpu.disabled = !presets.length || Boolean(waiting);
    settings.disabled = !canConfigure;

    const runtimePreset = presets.find(item => item.id === status?.session?.preset_id);
    const model = runtimePreset?.llama?.primary_model?.split('/').at(-1) || runtimePreset?.name || status?.session?.preset_id;
    const busy = Boolean(activeChat() || remoteGeneration() || state === 'BUSY');
    const label = phase === 'ready' ? (ready() ? (busy ? '生成中' : '文本就绪') : '等待文本隧道') :
      phase === 'stopping' ? '正在释放 · 仍可查看对话' : phase === 'offline' ? '文本离线' : '';
    const detail = [state, phase, label, model].join(':');
    if (detail !== detailKey) {
      detailKey = detail;
      details.replaceChildren(phase === 'boot' ? statusPill(state) : el('strong', {}, label));
      if (phase === 'boot') details.append(progress);
      if (phase === 'offline') details.append(offlineHint);
      if (phase === 'ready') details.append(el('span', { class: 'chat-model', title: model }, model), stats, timer);
    }
    if (phase === 'boot') {
      const downloads = status.job?.downloads ?? [];
      const percents = downloads.map(item => item.percent);
      if (percents.length && percents.every(Number.isFinite)) {
        progress.value = Math.max(0, Math.min(100, percents.reduce((sum, value) => sum + value, 0) / percents.length));
      } else progress.removeAttribute('value');
    }
    const account = current().status;
    offlineHint.textContent = status?.error ? errorMessage(status.error) :
      hasBillingWarning(account) ? '请先处理待确认的实例。' :
      ['MISSING', 'EXPIRED'].includes(account?.auth_state) ? '请在系统页授权 Colab。' :
      !presets.length ? '请先创建文本预设。' :
      selected()?.requires_tokens?.some(token => !selected().tokens_configured?.[token]) ? '当前预设缺少下载令牌。' : '';
    const gpuStats = status?.watchdog?.gpu;
    const speed = reply?.session_id === status?.session?.id ? reply?.tokens_per_second : metrics?.tokens_per_second;
    stats.textContent = [status?.session?.gpu ?? 'GPU —',
      mibToGib(gpuStats?.mem_used_mib) + ' / ' + mibToGib(gpuStats?.mem_total_mib),
      numberText(speed, 1) + ' tok/s'].join(' · ');
    tick();
  }

  function tick() {
    const time = '空闲 ' + clock(idleRemaining('text')) + (isStale('text') ? ' · 旧' : '');
    if (timer.textContent !== time) timer.textContent = time;
    if (running.has(getSlot('text').status?.state)) void read();
  }
  return {
    root, sidebar, render, tick, ready, request, selected, remoteGeneration, refresh: () => read(true),
    dispose() { disposed = true; },
  };
}
