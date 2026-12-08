import { post } from '../api.js';
import { current, idleRemaining, isStale, serverTime, update } from '../store.js';
import { confirmAction, trackLayer } from '../utils/a11y.js';
import { button, clock, cu, duration, el, hasBillingWarning, icon, provisioning, running, statusPill } from '../utils/format.js';
import { toast, withButton } from './toast.js';

export async function extendIdle() {
  await post('/session/keepalive', { extend_seconds: 900 });
  toast('已申请至少 15 分钟空闲保护，硬 TTL 继续计时。');
}

export function armCancel(onAccepted, initialLabel = '取消启动') {
  let until = 0;
  let timer;
  let inFlight = false;
  let runId;
  const reset = () => {
    clearInterval(timer);
    until = 0;
    control.textContent = initialLabel;
    control.classList.remove('btn-danger');
  };
  const tick = () => {
    const seconds = Math.ceil((until - performance.now()) / 1000);
    if (seconds <= 0 || current().status?.run_id !== runId || !control.isConnected) reset();
    else control.replaceChildren('确认取消 ', el('span', { class: 'num' }, seconds + 's'));
  };
  const control = button(initialLabel, async event => {
    const status = current().status;
    if (!provisioning.has(status?.state) || inFlight) return;
    if (until > performance.now() && status.run_id === runId) {
      reset();
      inFlight = true;
      await withButton(event, async () => {
        await post('/session/cancel');
        toast('正在取消启动并清理运行时。');
        await onAccepted();
      });
      inFlight = false;
      return;
    }
    until = performance.now() + 4000;
    runId = status.run_id;
    control.classList.add('btn-danger');
    tick();
    timer = setInterval(tick, 200);
  }, { kind: 'btn-stop' });
  control.addEventListener('keydown', event => { if (event.key === 'Escape') reset(); });
  return control;
}

function cooldownPanel(parent, trigger, status, stop) {
  const panel = el('div', { class: 'card popover stack', role: 'dialog', 'aria-label': '确认停止实例' });
  let release;
  const close = () => {
    if (!panel.isConnected) return;
    panel.remove();
    trigger.setAttribute('aria-expanded', 'false');
    document.removeEventListener('pointerdown', outside);
    release?.();
  };
  const outside = event => { if (!parent.contains(event.target)) close(); };
  const cancel = button('取消', close);
  const confirm = button('确认停止', event => withButton(event, async () => {
    await stop(true);
    close();
  }), { kind: 'btn-danger' });
  const uptime = (serverTime() ?? Date.now() / 1000) - (status.session?.ready_at ?? status.session?.created_at ?? 0);
  const hasSynced = current().latest.some(item => item.session_id === status.session?.id);
  panel.append(el('h3', {}, '停止当前实例？'),
    el('p', { class: 'muted' }, '已运行 ', el('span', { class: 'num' }, status.session ? duration(uptime) : '—'),
      hasSynced ? '。本会话已有出图进入画廊。' : '。近期出图中暂无本会话的同步记录。',
      '停止前将尝试同步已完成出图。'),
    el('div', { class: 'dialog-actions' }, cancel, confirm));
  trigger.setAttribute('aria-expanded', 'true');
  parent.append(panel);
  release = trackLayer(panel, close, cancel, trigger);
  document.addEventListener('pointerdown', outside);
  return close;
}

export function telemetryBar(root, rail, refreshStatus) {
  const state = el('div', { class: 'telemetry-item', role: 'status' });
  const gpu = el('span', { class: 'num telemetry-value' });
  const rate = el('span', { class: 'num dim' });
  const balance = el('span', { class: 'num telemetry-value' });
  const timer = el('span', { class: 'num telemetry-value' });
  const timerLabel = el('span', { class: 'dim' }, '空闲停止');
  const clockIcon = el('span', {}, icon('clock'));
  const warningIcon = el('span', { hidden: true }, icon('warning'));
  const timerGroup = el('div', { class: 'telemetry-item countdown', hidden: true }, clockIcon, warningIcon,
    el('div', { class: 'telemetry-pair' }, timerLabel, timer));
  const linkStatus = el('span', { class: 'pill', role: 'status', hidden: true });
  const extend = button('+15m 续命', event => withButton(event, extendIdle), { kind: 'btn-small num', glyph: 'plus' });
  const anchored = el('div', { class: 'anchored-action' });
  let renderedState;
  let actionKey;
  let warningLevel = 0;
  let runID;
  let closePopover;
  let dismissWarning;
  const refresh = button('刷新 CU 余额', event => withButton(event, async () => {
    const ccu = await post('/ccu/refresh');
    const status = current().status;
    if (status) update({ status: { ...status, ccu, auth_state: 'OK' } }, 'metrics');
    toast('CU 余额已刷新。');
  }), { iconOnly: true, glyph: 'refresh', kind: 'btn-quiet' });

  root.append(state, el('div', { class: 'telemetry-pair' }, gpu, rate),
    el('div', { class: 'telemetry-item' }, el('div', { class: 'telemetry-pair' }, el('span', { class: 'dim' }, 'CU 余额'), balance), refresh),
    linkStatus, timerGroup, extend, anchored);

  function renderButtons(status) {
    const key = (provisioning.has(status?.state) ? 'boot' : status?.state) + ':' + status?.run_id;
    if (actionKey === key) return;
    actionKey = key;
    closePopover?.();
    closePopover = null;
    anchored.replaceChildren();
    extend.hidden = !running.has(status?.state);
    if (provisioning.has(status?.state)) anchored.append(armCancel(refreshStatus));
    else if (running.has(status?.state)) {
      const busy = status.state === 'BUSY';
      const stop = async flush => {
        const latest = current().status;
        if (latest.run_id !== status.run_id || latest.state !== status.state) {
          throw new Error('实例状态已变化，请再次确认停止。');
        }
        await post('/session/stop', { force: false, flush_outputs: flush });
        toast('正在停止运行时。');
        await refreshStatus();
      };
      const trigger = button('立即停止', () => {
        if (!busy) {
          if (trigger.getAttribute('aria-expanded') === 'true') closePopover?.();
          else closePopover = cooldownPanel(anchored, trigger, current().status, stop);
          return;
        }
        const flush = el('input', { type: 'checkbox', checked: true });
        closePopover = confirmAction({
          title: '中断运行中的任务？', label: '停止实例', cancelLabel: '继续运行',
          message: 'Colab 实例停止后，正在运行和排队的任务都会中断。',
          extra: el('label', { class: 'check-row' }, flush, '停止前尝试同步已完成图片'),
          action: () => stop(flush.checked),
        });
      }, { glyph: 'stop', kind: 'btn-small btn-stop' });
      if (!busy) {
        trigger.setAttribute('aria-haspopup', 'dialog');
        trigger.setAttribute('aria-expanded', 'false');
      }
      anchored.append(trigger);
    }
  }

  function refreshClock() {
    const { status, connection } = current();
    const active = running.has(status?.state);
    const remaining = active ? idleRemaining() : null;
    const stale = isStale();
    const displayed = clock(remaining);
    if (timer.textContent !== displayed) timer.textContent = displayed;
    timerGroup.hidden = !active;
    timerGroup.classList.toggle('stale', stale);
    clockIcon.hidden = stale;
    warningIcon.hidden = !stale;
    const label = stale ? '空闲停止 · Stale' : '空闲停止';
    if (timerLabel.textContent !== label) timerLabel.textContent = label;
    const connectionText = stale && connection === 'polling' ? '轮询 · Stale' : stale ? '遥测断线 · Stale' : '';
    if (linkStatus.textContent !== connectionText) linkStatus.textContent = connectionText;
    linkStatus.hidden = !connectionText;
    const level = !stale && status?.state !== 'BUSY' && remaining !== null && remaining < 120 ? remaining <= 30 ? 2 : 1 : 0;
    timer.classList.toggle('amber', level === 1);
    timer.classList.toggle('critical', level === 2);
    const orphan = hasBillingWarning(status);
    rail.dataset.urgency = orphan ? '' : level === 2 ? 'critical' : level === 1 ? 'soon' : '';
    if (!active || status.run_id !== runID || (level === 0 && !stale && remaining !== null)) {
      warningLevel = 0;
      runID = status?.run_id;
      dismissWarning?.();
      dismissWarning = null;
    }
    if (level > warningLevel) {
      warningLevel = level;
      const label = level === 2 ? '运行时将在 30 秒内因空闲而停止。' : '空闲停止时间不足 2 分钟。';
      dismissWarning?.();
      dismissWarning = toast(label, {
        kind: 'warning', timeout: level === 2 ? 0 : 7000,
        label: level === 2 ? '+15m' : undefined,
        action: level === 2 ? extendIdle : undefined,
      });
      if (level === 1 && localStorage.getItem('my-colab-notify') === 'on' &&
          typeof Notification !== 'undefined' && Notification.permission === 'granted') {
        try { new Notification('my-colab · 空闲停止提醒', { body: label }); } catch { /* Toast stays available. */ }
      }
    }
  }

  return {
    render(status) {
      if (renderedState !== status?.state || !state.firstChild) {
        renderedState = status?.state;
        state.replaceChildren(statusPill(renderedState));
      }
      rail.dataset.state = hasBillingWarning(status) ? 'ORPHAN' : status?.state ?? 'IDLE';
      rail.dataset.phase = rail.dataset.state !== 'ORPHAN' && provisioning.has(status?.state) ? 'boot' : '';
      gpu.textContent = status?.session?.gpu ?? 'GPU —';
      rate.textContent = cu(status?.ccu?.consumption_rate_hourly) + ' CU/hr';
      balance.textContent = cu(status?.ccu?.current_balance);
      renderButtons(status);
      refreshClock();
    },
    tick: refreshClock,
  };
}
