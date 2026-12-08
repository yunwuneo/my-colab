import { post } from '../api.js';
import { idleRemaining, isStale, serverTime, telemetryTime } from '../store.js';
import {
  artifactThumb, button, clock, cu, duration, el, heading, icon, gib, mibToGib, numberText,
  relative, speed, statusPill, tunnelLabel,
} from '../utils/format.js';
import { openLightbox } from './lightbox.js';
import { toast, withButton } from './toast.js';

function metric(title, glyph) {
  const value = el('strong', { class: 'num metric-value' }, '—');
  const hint = el('span', { class: 'metric-note' });
  const root = el('article', { class: 'card metric' },
    el('div', { class: 'metric-label' }, icon(glyph), title), value, hint);
  return { root, value, hint };
}

export function runtimeBento(terminal, refreshStatus, onDelete) {
  const statusRoot = el('div', { class: 'actions' });
  const details = el('p', { class: 'muted' });
  const link = el('a', { class: 'btn btn-comfy', href: '/', target: 'my_colab_comfyui' }, '打开 ComfyUI', icon('external'));
  const reconnect = button('重连 SSH', event => withButton(event, async () => {
    await post('/session/reconnect', { force: false });
    toast('已请求重连 SSH。');
    await refreshStatus();
  }), { glyph: 'refresh' });
  const sync = button('同步出图', event => withButton(event, async () => {
    const result = await post('/outputs/sync');
    toast(result.queued ? '待同步文件已加入队列。' : '暂无新的待同步文件。');
  }), { glyph: 'refresh', kind: 'btn-small' });
  const latest = el('div', { class: 'latest-strip' });
  const latestEmpty = el('p', { class: 'muted' }, '暂无已同步出图。');
  const [gpu, queue, network, timers, billing, disk] = [
    metric('GPU 与显存', 'chip'), metric('任务队列', 'layers'), metric('网络吞吐', 'activity'),
    metric('运行时限', 'clock'), metric('CU 费率', 'bolt'), metric('主机磁盘', 'disk'),
  ];
  const log = el('details', { class: 'card section-card log-details' }, el('summary', {}, icon('terminal'), ' 运行日志'), terminal.root);
  log.addEventListener('toggle', () => { if (log.open) void terminal.load(); });
  const root = el('div', {}, heading('运行遥测'),
    el('div', { class: 'stack' },
      el('section', { class: 'runtime-hero card' },
        el('div', { class: 'stack' }, statusRoot, el('h2', {}, 'ComfyUI'), details),
        el('div', { class: 'actions' }, reconnect, link)),
      el('section', { class: 'metric-grid', 'aria-label': '实时遥测' }, [gpu, queue, network, timers, billing, disk].map(item => item.root)),
      el('section', { class: 'card section-card stack' },
        el('div', { class: 'section-heading' }, el('h2', {}, '最新出图'), el('div', { class: 'actions' }, sync,
          el('a', { class: 'btn btn-small', href: '#gallery' }, '打开画廊'))), latest, latestEmpty),
      log));
  let latestSignature;
  let stateSignature;
  let visibleArtifacts = [];
  let currentState;

  function render(snapshot) {
    currentState = snapshot;
    const { status, metrics } = snapshot;
    const session = status.session;
    const watchdog = status.watchdog;
    const gpuStats = watchdog?.gpu;
    const stateKey = status.state + status.tunnel_state;
    if (stateSignature !== stateKey) {
      stateSignature = stateKey;
      statusRoot.replaceChildren(statusPill(status.state), el('span', { class: 'pill' }, tunnelLabel[status.tunnel_state] ?? '—'));
    }
    details.textContent = session?.name ?? '运行时信息正在载入';
    reconnect.hidden = status.tunnel_state === 'CONNECTED';
    reconnect.disabled = !session?.endpoint;
    gpu.value.textContent = session?.gpu ?? '—';
    const used = mibToGib(gpuStats?.mem_used_mib);
    const total = mibToGib(gpuStats?.mem_total_mib);
    const watts = Number.isFinite(gpuStats?.power_w) ? numberText(gpuStats.power_w, 1) + ' W' : '—';
    const util = Number.isFinite(gpuStats?.util_pct) ? numberText(gpuStats.util_pct, 1) + '%' : '—';
    gpu.hint.replaceChildren(el('span', { class: 'num' }, used + ' / ' + total + ' · ' + util + ' · ' + watts));
    queue.value.textContent = numberText(metrics?.queue_running) + ' / ' + numberText(metrics?.queue_pending);
    queue.hint.textContent = '执行中 / 等待中';
    network.value.textContent = speed(Number.isFinite(watchdog?.net_kbps) ? watchdog.net_kbps * 1024 : null);
    network.hint.textContent = watchdog?.updated_at ? 'VM 更新于 ' + relative(watchdog.updated_at) : '等待 VM 遥测';
    billing.value.textContent = cu(status.ccu?.consumption_rate_hourly) + ' CU/hr';
    billing.hint.replaceChildren('账户余额 ', el('span', { class: 'num' }, cu(status.ccu?.current_balance) + ' CU'));
    disk.value.textContent = gib(status.disk?.free_bytes);
    disk.hint.replaceChildren('可用 / ', el('span', { class: 'num' }, gib(status.disk?.total_bytes)));
    const items = snapshot.latest;
    const key = items.map(item => item.id).join(',');
    if (latestSignature !== key) {
      latestSignature = key;
      visibleArtifacts = items;
      latest.replaceChildren(...items.map((item, index) => {
        const control = el('button', { class: 'artifact-open card', type: 'button', 'aria-label': '预览 ' + item.filename, title: item.filename },
          artifactThumb(item));
        control.addEventListener('click', () => openLightbox(visibleArtifacts, index, onDelete));
        return control;
      }));
      latest.hidden = !items.length;
      latestEmpty.hidden = Boolean(items.length);
    }
    tick();
  }

  function tick() {
    const { status, metrics } = currentState ?? {};
    const session = status?.session;
    const stale = isStale();
    const clockTime = telemetryTime();
    const time = Number.isFinite(metrics?.ttl_remaining_seconds) ?
      Math.max(0, metrics.ttl_remaining_seconds - Math.max(0, clockTime - metrics.receivedAt) / 1000)
      : session ? Math.max(0, session.ttl_seconds - Math.max(0, serverTime(clockTime) - session.created_at)) : null;
    timers.value.textContent = duration(time);
    timers.hint.replaceChildren('空闲 ', el('span', { class: 'num' }, clock(idleRemaining())), stale ? ' · Stale' : '');
  }

  return { root, render, tick };
}

export function stoppingView() {
  return el('div', {}, heading('正在释放实例', '控制面正在执行停止与清理。'),
    el('section', { class: 'card section-card stack' }, statusPill('STOPPING'),
      el('p', { class: 'muted' }, '已同步的出图可继续在画廊访问。'),
      el('div', {}, el('a', { class: 'btn', href: '#gallery' }, icon('image'), '进入离线画廊'))));
}
