import { connectEvents } from './sse.js';
import { api } from './api.js';
import { downloadRows, pipelineSteps } from './components/boot_pipeline.js';
import { withButton } from './components/toast.js';
import { button, el, hasBillingWarning, provisioning, running, statusLabel, statusPill, uncleanedEndpoints } from './utils/format.js';

const info = document.getElementById('gate-status');
const progress = document.getElementById('gate-progress');
const rail = document.getElementById('gate-rail');
const texts = {
  IDLE: '运行时处于空闲状态。可从控制台选择预设并启动。',
  STOPPING: '正在释放运行时。已同步出图可在控制台画廊查看。',
  ERROR: '运行时出现故障。请在控制台查看状态与清理结果。',
};
let status;
let connection = 'connecting';
let reloading = false;
let linkSignature;
let retryTimer;
let retryDelay = 500;
let statusRequest;
let stopped = false;

function draw() {
  const state = status?.state;
  const warning = hasBillingWarning(status);
  const connected = running.has(state) && status.tunnel_state === 'CONNECTED';
  const driver = status?.system?.driver;
  if (!reloading && !warning && connected && driver === 'comfyui') {
    reloading = true;
    if (location.pathname === '/') location.reload();
    else location.replace('/');
    return;
  }
  rail.dataset.state = warning ? 'ORPHAN' : state ?? 'IDLE';
  rail.dataset.phase = provisioning.has(state) && rail.dataset.state !== 'ORPHAN' ? 'boot' : '';
  if (state) document.title = 'ComfyUI · ' + statusLabel(state) + ' · my-colab';
  const waiting = connection === 'offline' || connection === 'polling';
  const endpoint = uncleanedEndpoints(status).join(' / ');
  const hasOrphans = Boolean(status?.orphans?.length);
  const signature = [state, status?.tunnel_state, driver, waiting, warning, hasOrphans, endpoint].join(':');
  if (signature === linkSignature) return;
  linkSignature = signature;
  const description = texts[state] ?? (connected ? '正在读取运行时状态。'
    : running.has(state) ? '等待 SSH 隧道恢复，连接后将自动进入。'
    : state ? 'ComfyUI 就绪后，此页面会自动进入工作区。' : '正在查询运行时。');
  info.replaceChildren(statusPill(state),
    el('p', { class: 'muted gate-copy' }, description),
    ...(waiting ? [el('p', { class: 'dim' }, '遥测重连中')] : []),
    ...(warning ? [el('div', { class: 'gate-billing stack' },
      el('strong', {}, hasOrphans ? '发现孤儿实例，请在控制台处理。' : '运行时清理尚未确认，启动已锁定。'),
      !hasOrphans && endpoint && el('code', { class: 'num' }, endpoint),
      !hasOrphans && button('重新扫描', event => withButton(event, async () => {
        await api('/orphans?refresh=1');
        await refreshStatus();
      }), { kind: 'btn-small btn-quiet', glyph: 'refresh' }))] : []));
}

function showProgress() {
  progress.replaceChildren();
  if (!provisioning.has(status?.state)) return;
  progress.append(el('div', { class: 'stack' }, pipelineSteps(status.state),
    ...downloadRows(status.job?.downloads)));
}

function apply(data) {
  if (status?.server_ts > data.server_ts) return;
  status = data;
  draw();
  showProgress();
  scheduleRetry();
}

function scheduleRetry() {
  if (stopped || !running.has(status?.state) || status.tunnel_state !== 'CONNECTED' || status.system?.driver) {
    clearTimeout(retryTimer);
    retryTimer = undefined;
    retryDelay = 500;
    return;
  }
  if (retryTimer !== undefined) return;
  retryTimer = setTimeout(async () => {
    try { await refreshStatus(); }
    catch { /* Retry while the runtime driver is unknown. */ }
    finally {
      retryTimer = undefined;
      retryDelay = Math.min(retryDelay * 2, 8000);
      scheduleRetry();
    }
  }, retryDelay);
}

function refreshStatus() {
  statusRequest ??= api('/status').then(apply).finally(() => { statusRequest = undefined; });
  return statusRequest;
}

const close = connectEvents({
  connection(next) { connection = next; draw(); },
  event(type, payload) {
    if (['state_changed', 'download_progress', 'error'].includes(type) && payload.slot && payload.slot !== 'image') return;
    if (type === 'snapshot') apply(payload);
    else if (type === 'state_changed') {
      if (status) {
        const newRun = payload.run_id && payload.run_id !== status.run_id;
        const base = newRun ? { ...status, session: null, system: null } : status;
        apply({ ...base, ...payload });
      }
      void refreshStatus().catch(() => {});
    } else if (type === 'download_progress' && status && payload.run_id === status.run_id) {
      apply({ ...status, job: payload.job, server_ts: payload.server_ts });
    } else if (type === 'error' && status && (!payload.run_id || payload.run_id === status.run_id)) {
      apply({ ...status, error: payload.error, server_ts: payload.server_ts });
    } else if (type === 'orphan_alert' && status) {
      apply({ ...status, ...payload });
    }
  },
});
void refreshStatus().catch(() => {});
window.addEventListener('pagehide', event => {
  if (!event.persisted) {
    stopped = true;
    clearTimeout(retryTimer);
    close();
  }
});
