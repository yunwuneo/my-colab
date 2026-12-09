import { cancelSlot, keepaliveSlot, post, stopSlot } from '../api.js';
import { current, getSlot, idleRemaining, isStale, SLOT_NAMES, update } from '../store.js';
import { confirmAction, trackLayer } from '../utils/a11y.js';
import { button, clock, cu, el, hasBillingWarning, icon, provisioning, running, statusLabel, statusPill, tunnelLabel } from '../utils/format.js';
import { toast, withButton } from './toast.js';

export const SLOT_LABEL = { image: '生图', text: '文本' };
export const slotLink = slot => '#dashboard?slot=' + slot;

export async function extendIdle(slot = 'image') {
  const minutes = slot === 'text' ? 10 : 15;
  await keepaliveSlot(slot, minutes * 60);
  toast('[' + SLOT_LABEL[slot] + ' · 续命] 已申请至少 ' + minutes + ' 分钟空闲保护，硬 TTL 继续计时。');
}

export function armCancel(onAccepted, initialLabel = '取消启动', slot = 'image') {
  let until = 0;
  let timer;
  let runId;
  const reset = () => {
    clearInterval(timer);
    until = 0;
    control.textContent = initialLabel;
    control.classList.remove('btn-danger');
  };
  const tick = () => {
    const seconds = Math.ceil((until - performance.now()) / 1000);
    if (seconds <= 0 || getSlot(slot).status?.run_id !== runId || !control.isConnected) reset();
    else control.textContent = '确认取消 ' + seconds + 's';
  };
  const control = button(initialLabel, event => {
    const status = getSlot(slot).status;
    if (!provisioning.has(status?.state)) return;
    if (until > performance.now() && status.run_id === runId) {
      reset();
      void withButton(event, async () => {
        await cancelSlot(slot);
        toast('[' + SLOT_LABEL[slot] + ' · 取消] 正在清理运行时。');
        await onAccepted();
      });
      return;
    }
    until = performance.now() + 4000;
    runId = status.run_id;
    control.classList.add('btn-danger');
    tick();
    timer = setInterval(tick, 200);
  }, { kind: 'btn-small btn-stop' });
  control.addEventListener('keydown', event => { if (event.key === 'Escape') reset(); });
  return control;
}

export function confirmSlotStop(slot, refreshStatus) {
  const status = getSlot(slot).status;
  if (!running.has(status?.state)) return;
  const image = slot === 'image';
  const flush = el('input', { type: 'checkbox', checked: true });
  return confirmAction({
    title: '停止' + SLOT_LABEL[slot] + '运行时？',
    message: image ? '正在运行或排队的生图任务会中断。' : '生成中的回复会停止，已保存的对话仍可查看。',
    label: '确认停止', cancelLabel: '继续运行',
    extra: image && el('label', { class: 'check-row' }, flush, '停止前尝试同步已完成的出图'),
    action: async () => {
      const latest = getSlot(slot).status;
      if (!running.has(latest?.state) || latest.run_id !== status.run_id) {
        throw new Error('运行时状态已变化，请再次确认。');
      }
      await stopSlot(slot, { force: false, flush_outputs: image && flush.checked });
      await refreshStatus();
    },
  });
}

export function slotActions(slot, status, refresh, close = () => {}, consoleLink = false) {
  const state = status?.state;
  const image = slot === 'image';
  const controls = [];
  if (provisioning.has(state)) controls.push(armCancel(refresh, '取消启动', slot));
  if (running.has(state)) {
    controls.push(button(image ? '+15m' : '+10m', event => withButton(event, () => extendIdle(slot)),
      { kind: 'btn-small num', glyph: 'plus' }));
    controls.push(button('停止', () => { close(); confirmSlotStop(slot, refresh); }, { kind: 'btn-small btn-stop', glyph: 'stop' }));
  }
  if (!image || (running.has(state) && status.tunnel_state === 'CONNECTED')) {
    const link = el('a', { class: 'btn btn-small', href: image ? '/' : '#chat', target: image ? 'my_colab_comfyui' : null },
      icon(image ? 'external' : 'chat'), image ? '打开 ComfyUI' : '进入对话');
    link.addEventListener('click', close);
    controls.push(link);
  }
  if (consoleLink) {
    const link = el('a', { class: 'btn btn-small', href: slotLink(slot) }, '去控制台');
    link.addEventListener('click', close);
    controls.push(link);
  }
  return controls;
}

export function telemetryBar(root, rail, refreshStatus) {
  const capsules = el('div', { class: 'telemetry-slots' });
  const balance = el('span', { class: 'num' });
  const rate = el('span', { class: 'num dim cu-rate' });
  const refresh = button('刷新 CU 余额', event => withButton(event, async () => {
    const ccu = await post('/ccu/refresh');
    const status = current().status;
    if (status) update({ status: { ...status, ccu, auth_state: 'OK' } }, 'metrics');
    toast('CU 余额已刷新。');
  }), { glyph: 'refresh', iconOnly: true, kind: 'btn-quiet' });
  const meta = el('div', { class: 'telemetry-meta', 'aria-label': '计算单元余额' }, balance, rate, refresh);
  const warnings = new Map();
  const views = new Map();
  let closePopover;
  root.append(capsules, meta);

  for (const slot of SLOT_NAMES) {
    const panelTrigger = button(SLOT_LABEL[slot] + '运行时', open, { kind: 'slot-capsule' });
    const stateText = el('span', { class: 'capsule-state' });
    const timer = el('span', { class: 'num', hidden: true });
    panelTrigger.replaceChildren(el('span', { class: 'slot-dot' }), el('b', {}, slot === 'image' ? 'IMG' : 'TXT'), stateText, timer);
    panelTrigger.setAttribute('aria-haspopup', 'dialog');
    panelTrigger.setAttribute('aria-expanded', 'false');
    const holder = el('div', { class: 'slot-capsule-wrap', 'data-slot': slot }, panelTrigger);
    const view = { panelTrigger, stateText, timer, segment: rail.querySelector('[data-slot="' + slot + '"]') };
    views.set(slot, view);
    capsules.append(holder);

    function open() {
      const wasOpen = panelTrigger.getAttribute('aria-expanded') === 'true';
      closePopover?.();
      if (wasOpen) return;
      const { status } = getSlot(slot);
      const panelTimer = el('span', { class: 'num' }, clock(idleRemaining(slot)));
      const panel = el('div', { class: 'card slot-popover stack', role: 'dialog', 'aria-label': SLOT_LABEL[slot] + '运行时', tabindex: '-1' },
        el('div', { class: 'section-heading' }, el('h3', {}, SLOT_LABEL[slot] + '运行时'), button('关闭', close, { glyph: 'close', iconOnly: true })),
        el('div', { class: 'actions' }, statusPill(status?.state), el('span', { class: 'num' }, status?.session?.gpu ?? 'GPU —')),
        el('p', { class: 'muted' }, tunnelLabel[status?.tunnel_state] ?? '隧道 —', ' · 空闲 ', panelTimer),
        el('div', { class: 'actions' }, slotActions(slot, status, refreshStatus, close, true)));
      const outside = event => { if (!holder.contains(event.target)) close(); };
      panelTrigger.setAttribute('aria-expanded', 'true');
      holder.append(panel);
      const release = trackLayer(panel, close, null, panelTrigger);
      document.addEventListener('pointerdown', outside);
      view.panelTimer = panelTimer;
      closePopover = close;

      function close() {
        if (!panel.isConnected) return;
        view.panelTimer = null;
        panelTrigger.setAttribute('aria-expanded', 'false');
        document.removeEventListener('pointerdown', outside);
        panel.remove();
        closePopover = null;
        release();
      }
    }
  }

  function tick() {
    for (const [slot, view] of views) {
      const { status } = getSlot(slot);
      const active = running.has(status?.state);
      const stale = isStale(slot);
      const remaining = active ? idleRemaining(slot) : null;
      const level = !stale && status?.state !== 'BUSY' && remaining !== null && remaining < 120 ? remaining <= 30 ? 2 : 1 : 0;
      const displayed = clock(remaining) + (stale ? ' · 旧' : '');
      if (view.timer.textContent !== displayed) view.timer.textContent = displayed;
      if (view.panelTimer) view.panelTimer.textContent = displayed;
      view.timer.hidden = !active;
      view.timer.classList.toggle('amber', level === 1);
      view.timer.classList.toggle('critical', level === 2);
      view.segment.dataset.urgency = level === 2 ? 'critical' : level === 1 ? 'soon' : '';
      let warning = warnings.get(slot);
      if (!warning || warning.id !== status?.run_id || !active || (!stale && level === 0)) {
        warning?.dismiss?.();
        warning = { id: status?.run_id, level: 0 };
        warnings.set(slot, warning);
      }
      if (level <= warning.level) continue;
      const label = '[' + SLOT_LABEL[slot] + ' · 空闲停止] ' + (level === 2 ? '剩余 30 秒以内。' : '剩余不到 2 分钟。');
      warning.dismiss?.();
      warning.level = level;
      warning.dismiss = toast(label, {
        kind: 'warning', timeout: level === 2 ? 0 : 7000, label: level === 2 ? slot === 'image' ? '+15m' : '+10m' : undefined,
        action: level === 2 ? () => extendIdle(slot) : undefined,
      });
      try {
        if (level === 1 && localStorage.getItem('my-colab-notify') === 'on' && globalThis.Notification?.permission === 'granted') {
          new Notification('my-colab', { body: label });
        }
      } catch { /* The toast also works without desktop notifications. */ }
    }
  }

  return {
    render(status) {
      for (const [slot, view] of views) {
        const value = getSlot(slot).status;
        const state = value?.state;
        const key = [state, value?.run_id, value?.session?.gpu, value?.tunnel_state].join(':');
        if (view.key !== key) {
          if (view.panelTimer) closePopover?.();
          view.key = key;
          view.stateText.textContent = statusLabel(state);
          view.panelTrigger.dataset.state = state ?? 'IDLE';
          view.panelTrigger.setAttribute('aria-label', SLOT_LABEL[slot] + '运行时 · ' + statusLabel(state));
          view.segment.dataset.state = state ?? 'IDLE';
          view.segment.dataset.phase = provisioning.has(state) ? 'boot' : '';
        }
      }
      rail.dataset.orphan = String(hasBillingWarning(status));
      balance.textContent = cu(status?.ccu?.current_balance) + ' CU';
      rate.textContent = cu(status?.ccu?.consumption_rate_hourly) + ' CU/h';
      tick();
    },
    tick,
    close: () => closePopover?.(),
  };
}
