import { getConversation, listConversations, post, reconnectSlot } from '../api.js';
import { getSlot, idleRemaining, isStale, serverTime, telemetryTime } from '../store.js';
import {
  artifactThumb, button, clock, cu, duration, el, heading, icon, gib, mibToGib, numberText,
  relative, speed, statusPill, tunnelLabel,
} from '../utils/format.js';
import { openLightbox } from './lightbox.js';
import { modelDownloader } from './model_downloader.js';
import { toast, withButton } from './toast.js';

function metric(title, glyph) {
  const value = el('strong', { class: 'num metric-value' }, '—');
  const hint = el('span', { class: 'metric-note' });
  const root = el('article', { class: 'card metric' },
    el('div', { class: 'metric-label' }, icon(glyph), title), value, hint);
  return { root, value, hint };
}

export function runtimeBento(terminal, refreshStatus, onDelete) {
  const downloader = modelDownloader(refreshStatus);
  const statusRoot = el('div', { class: 'actions' });
  const details = el('p', { class: 'muted' });
  const link = el('a', { class: 'btn btn-comfy', href: '/', target: 'my_colab_comfyui' }, '打开 ComfyUI', icon('external'));
  const reconnect = button('重连 SSH', event => withButton(event, async () => {
    await reconnectSlot('image', false);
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
  const root = el('div', {}, heading('运行遥测', null, null, 'h2'),
    el('div', { class: 'stack' },
      el('section', { class: 'runtime-hero card' },
        el('div', { class: 'stack' }, statusRoot, el('h2', {}, 'ComfyUI'), details),
        el('div', { class: 'actions' }, reconnect, downloader.trigger, link)),
      el('section', { class: 'metric-grid', 'aria-label': '实时遥测' }, [gpu, queue, network, timers, billing, disk].map(item => item.root)),
      downloader.bento,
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
    downloader.render(status);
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

  return { root, render, tick, dispose: downloader.dispose };
}

export function stoppingView(slot = 'image') {
  const text = slot === 'text';
  return el('div', {}, heading('正在释放实例', '控制面正在执行停止与清理。', null, 'h2'),
    el('section', { class: 'card section-card stack' }, statusPill('STOPPING'),
      el('p', { class: 'muted' }, text ? '已保存的对话仍可查看。' : '已同步的出图可继续在画廊访问。'),
      el('div', {}, el('a', { class: 'btn', href: text ? '#chat' : '#gallery' }, icon(text ? 'chat' : 'image'), text ? '进入对话' : '进入离线画廊'))));
}

export function textRuntimeBento(terminal, refreshStatus) {
  const details = el('p', { class: 'muted' });
  const state = el('div', { class: 'actions' });
  const reconnect = button('重连 SSH', event => withButton(event, async () => {
    await reconnectSlot('text');
    await refreshStatus();
  }), { glyph: 'refresh' });
  const [gpu, context, inference, timers] = [metric('GPU 与显存', 'chip'), metric('上下文与 KV 缓存', 'layers'),
    metric('推理速度', 'activity'), metric('空闲停止', 'clock')];
  const recent = el('div', { class: 'recent-chats' }, el('p', { class: 'dim' }, '正在读取最近对话…'));
  const log = el('details', { class: 'card section-card log-details' }, el('summary', {}, icon('terminal'), ' 运行日志'), terminal.root);
  log.addEventListener('toggle', () => { if (log.open) void terminal.load(); });
  const root = el('div', { class: 'stack' }, heading('运行遥测', null, null, 'h2'),
    el('section', { class: 'runtime-hero card', 'data-slot': 'text' },
      el('div', { class: 'stack' }, state, el('h2', {}, 'llama.cpp'), details),
      el('div', { class: 'actions' }, reconnect, el('a', { class: 'btn btn-text', href: '#chat' }, icon('chat'), '进入对话'))),
    el('section', { class: 'metric-grid', 'aria-label': '实时遥测' }, [gpu, context, inference, timers].map(item => item.root)),
    el('section', { class: 'card section-card stack' }, el('h2', {}, '最近对话'), recent), log);
  const controller = new AbortController();
  let stateKey;
  let detailsKey;

  async function loadRecent() {
    try {
      const { items } = await listConversations({ limit: 5 }, controller.signal);
      if (controller.signal.aborted) return;
      recent.replaceChildren(...items.map(item => el('a', { href: '#chat?id=' + encodeURIComponent(item.id) },
        el('strong', {}, item.title), el('small', { class: 'dim' }, item.last_message_preview || relative(item.updated_at)))));
      if (!items.length) recent.append(el('p', { class: 'dim' }, '暂无对话。'));
      const histories = await Promise.allSettled(items.map(item => getConversation(item.id, { limit: 8 }, controller.signal)));
      if (controller.signal.aborted) return;
      const runtime = getSlot('text').status?.session;
      const reply = histories.flatMap(result => result.value?.messages ?? [])
        .filter(item => item.session_id === runtime?.id && Number.isFinite(item.tokens_per_second))
        .sort((a, b) => b.created_at - a.created_at)[0];
      if (reply) {
        inference.value.textContent = numberText(reply.tokens_per_second, 1) + ' tok/s';
        inference.hint.textContent = '本次运行最近一条回复';
      }
    } catch (error) {
      if (!controller.signal.aborted) recent.replaceChildren(el('p', { class: 'critical' }, error.message),
        button('重试', loadRecent, { kind: 'btn-small', glyph: 'refresh' }));
    }
  }

  function tick() {
    timers.value.textContent = clock(idleRemaining('text'));
    timers.hint.textContent = isStale('text') ? '遥测已过期' : '硬 TTL 独立计时';
  }
  return {
    root, mount: loadRecent, tick, dispose: () => controller.abort(),
    render(snapshot) {
      const { status, metrics } = getSlot('text');
      const session = status.session;
      const preset = snapshot.presets?.find(item => item.id === session?.preset_id);
      const key = status.state + ':' + status.tunnel_state;
      if (key !== stateKey) {
        stateKey = key;
        state.replaceChildren(statusPill(status.state), el('span', { class: 'pill' }, tunnelLabel[status.tunnel_state] ?? '—'));
      }
      const model = preset?.llama?.primary_model?.split('/').at(-1) ?? preset?.name ?? session?.preset_id ?? '正在读取模型';
      if (model !== detailsKey) { details.textContent = model; detailsKey = model; }
      reconnect.hidden = status.tunnel_state === 'CONNECTED';
      reconnect.disabled = !session?.endpoint;
      gpu.value.textContent = session?.gpu ?? '—';
      gpu.hint.textContent = mibToGib(status.watchdog?.gpu?.mem_used_mib) + ' / ' + mibToGib(status.watchdog?.gpu?.mem_total_mib);
      context.value.textContent = numberText(session?.ctx_size ?? preset?.llama?.ctx_size);
      context.hint.textContent = preset?.llama ? 'K ' + preset.llama.cache_type_k + ' · V ' + preset.llama.cache_type_v : '';
      if (!inference.hint.textContent) inference.hint.textContent = '完成回复后显示采样速率';
      if (Number.isFinite(metrics?.tokens_per_second)) inference.value.textContent = numberText(metrics.tokens_per_second, 1) + ' tok/s';
      tick();
    },
  };
}
