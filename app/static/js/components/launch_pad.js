import { api, errorMessage, startSlot } from '../api.js';
import { current, getSlot } from '../store.js';
import { announce } from '../utils/a11y.js';
import { authLabel, button, duration, el, gib, hasBillingWarning, heading, icon, provisioning, running } from '../utils/format.js';
import { toast } from './toast.js';

const GPUS = ['T4', 'L4', 'G4', 'A100', 'H100', 'CPU'];
const STRATEGIES = [
  ['省钱优先', ['T4', 'L4', 'G4', 'A100', 'H100']],
  ['均衡推荐', ['L4', 'G4', 'T4', 'A100', 'H100']],
  ['极速旗舰', ['H100', 'A100', 'G4', 'L4', 'T4']],
];
const HIGH_RAM = new Set(['CPU', 'T4', 'A100']);

function slider(title, initial, minimum, maximum, step) {
  const value = el('output', { class: 'num' });
  const control = el('input', { type: 'range', min: minimum, max: maximum, step, value: initial, 'aria-label': title });
  let override;
  function paint() {
    value.textContent = Number.isFinite(override) ? duration(override) : '服务默认';
    control.setAttribute('aria-valuetext', value.textContent);
  }
  function set(seconds) {
    override = Number.isFinite(seconds) ? seconds : undefined;
    control.max = Math.max(maximum, seconds ?? initial);
    control.value = seconds ?? initial;
    paint();
  }
  control.addEventListener('input', () => { override = Number(control.value); paint(); });
  set(null);
  return {
    set, seconds: () => override,
    root: el('label', { class: 'slider-row' }, el('span', {}, title, value), control),
  };
}

export function launchPad({ presets, refreshStatus, onStart, slot, draft }) {
  const text = slot === 'text';
  const other = text ? 'image' : 'text';
  presets = presets.filter(preset => (preset.driver ?? 'comfyui') === (text ? 'llama_cpp' : 'comfyui'));
  const root = el('div', {}, heading('启动台', text ? '选择文本模型与 GPU。' : '选择工作负载与 GPU，按需启动 ComfyUI。', null, 'h2'));
  const choices = el('div', { class: 'preset-choices', role: 'radiogroup', 'aria-label': '工作负载预设' });
  const queue = el('ol', { class: 'gpu-list', 'aria-label': 'GPU 候选优先级' });
  const available = el('div', { class: 'actions', 'aria-label': '添加候选 GPU' });
  const note = el('p', { class: 'field-help' },
    'Colab 仅 CPU / T4 / A100 支持 High-RAM，L4 / G4 / H100 将自动忽略。');
  const high = el('input', { type: 'checkbox', 'aria-label': 'High-RAM' });
  const idle = slider('空闲停止', text ? 480 : 600, 60, 3600, 60);
  const ttl = slider('硬 TTL', text ? 7200 : 10800, 600, 21600, 300);
  const resetTimes = button('恢复默认', () => {
    idle.set(selected?.idle_seconds);
    ttl.set(selected?.ttl_seconds);
  }, { kind: 'btn-small btn-quiet' });
  const message = el('div', { class: 'stack' });
  const launch = button('启动 Colab', launchSession, { kind: (text ? 'btn-text' : 'btn-primary') + ' launch-submit', glyph: 'play' });
  const strategy = el('div', { class: 'actions', 'aria-label': 'GPU 排序策略' });
  let selected;
  let gpus = [];
  let dragged = null;
  let pending = false;
  let status;
  const radios = new Map();

  function choose(preset) {
    selected = preset;
    gpus = [...preset.gpu_candidates];
    high.checked = preset.high_mem;
    idle.set(preset.idle_seconds);
    ttl.set(preset.ttl_seconds);
    drawQueue();
    updateStatus(status);
  }

  for (const preset of presets) {
    const radio = el('input', { type: 'radio', name: 'launch-preset', value: preset.id });
    radios.set(preset.id, radio);
    radio.addEventListener('change', () => choose(preset));
    const bytes = preset.models.reduce((size, model) => size + (model.size_bytes ?? 0), 0);
    const description = {
      'pure-comfyui': '基础环境，适合自备模型与工作流。',
      'sdxl-base': 'SDXL 基础模型，包含文本编码器与 VAE。',
      'flux1-schnell-fp8': '四步 Schnell 工作流的一体化 FP8 模型。',
      'flux1-dev-gguf': 'GGUF 扩散模型、文本编码器与受限访问的 VAE。',
    };
    const known = preset.models.every(model => Number.isFinite(model.size_bytes));
    const size = preset.models.length ? (bytes ? (known ? '' : '≥ ') + gib(bytes) : '模型大小未知') : '无预置模型';
    choices.append(el('label', { class: 'preset-choice' },
      el('span', { class: 'choice-title' }, radio, el('strong', {}, preset.name)),
      el('small', {}, preset.builtin ? description[preset.id] ?? preset.description : preset.description),
      el('span', { class: 'num' }, size)));
  }
  for (const [label, order] of STRATEGIES) {
    strategy.append(button(label, () => {
      gpus = [...order];
      drawQueue();
      announce('已应用' + label + '策略。');
    }, { kind: 'btn-small btn-quiet' }));
  }

  function drawQueue(focus) {
    queue.replaceChildren();
    available.replaceChildren();
    high.disabled = !gpus.some(gpu => HIGH_RAM.has(gpu));
    if (high.disabled) high.checked = false;
    for (const [index, gpu] of gpus.entries()) {
      const row = el('li', { class: 'gpu-row', draggable: 'true', tabindex: '0', 'aria-label': gpu + '，第 ' + (index + 1) + ' 优先' },
        el('span', { class: 'gpu-grip' }, icon('grip')), el('strong', { class: 'num' }, gpu));
      const arrows = [
        button('上移 ' + gpu, () => move(gpu, index - 1), { glyph: 'up', iconOnly: true, disabled: index === 0 }),
        button('下移 ' + gpu, () => move(gpu, index + 1), { glyph: 'down', iconOnly: true, disabled: index === gpus.length - 1 }),
        button('移除 ' + gpu, () => {
          gpus = gpus.filter(item => item !== gpu);
          drawQueue(gpus[Math.min(index, gpus.length - 1)]);
        }, { glyph: 'close', iconOnly: true, disabled: gpus.length < 2 }),
      ];
      row.append(...arrows);
      row.addEventListener('keydown', event => {
        if (!event.altKey || !['ArrowUp', 'ArrowDown'].includes(event.key)) return;
        event.preventDefault();
        move(gpu, index + (event.key === 'ArrowUp' ? -1 : 1));
      });
      row.addEventListener('dragstart', event => {
        dragged = gpu;
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', gpu);
      });
      row.addEventListener('dragover', event => {
        if (dragged && dragged !== gpu) { event.preventDefault(); row.dataset.drop = ''; }
      });
      row.addEventListener('dragleave', () => delete row.dataset.drop);
      row.addEventListener('dragend', () => { dragged = null; delete row.dataset.drop; });
      row.addEventListener('drop', event => {
        event.preventDefault();
        if (dragged) move(dragged, index);
        dragged = null;
      });
      queue.append(row);
      if (focus === gpu) row.focus();
    }
    for (const gpu of GPUS.filter(item => !gpus.includes(item))) {
      available.append(button('加入 ' + gpu, () => { gpus.push(gpu); drawQueue(gpu); },
        { glyph: 'plus', kind: 'btn-small num' }));
    }
  }

  function move(gpu, destination) {
    const index = gpus.indexOf(gpu);
    if (index < 0 || destination < 0 || destination >= gpus.length || index === destination) return;
    gpus.splice(index, 1);
    gpus.splice(destination, 0, gpu);
    drawQueue(gpu);
    announce(gpu + ' 已移至第 ' + (destination + 1) + ' 位。');
  }

  function updateStatus(next) {
    status = next;
    const orphan = hasBillingWarning(current().status);
    const missing = selected?.requires_tokens.filter(token => !selected.tokens_configured?.[token]) ?? [];
    const authMissing = ['MISSING', 'EXPIRED'].includes(current().status?.auth_state);
    launch.disabled = pending || !selected || orphan || missing.length > 0 || authMissing || !next ||
      !['IDLE', 'ERROR'].includes(next.state);
    const otherState = getSlot(other).status?.state;
    const otherActive = running.has(otherState) || provisioning.has(otherState);
    message.replaceChildren(
      ...(otherActive ? [el('p', { class: 'notice muted' },
        (provisioning.has(otherState) ? '另一槽位正在启动。' : '另一槽位正在运行。') + '并行运行时，两台实例各自消耗 CU。')] : []),
      ...(orphan ? [el('p', { class: 'notice notice-warning' }, '请先确认现有运行时已清理。')] : []),
      ...(next?.error ? [el('p', { class: 'notice notice-warning' }, errorMessage(next.error))] : []),
      ...(missing.length ? [el('p', { class: 'notice notice-warning' }, '请在服务配置中设置 ', el('code', {}, missing.join(' / ')), '。')] : []),
      ...(authMissing ? [el('p', { class: 'notice notice-warning' }, authLabel[current().status?.auth_state], '。', el('a', { href: '#system', class: 'btn btn-small' }, '打开系统设置'))] : []),
    );
  }

  async function launchSession() {
    if (launch.disabled) return;
    pending = true;
    updateStatus(status);
    try {
      const { orphans } = await api('/orphans?refresh=1');
      if (orphans.length) {
        await refreshStatus();
        throw new Error('发现现有实例，请先处理孤儿实例。');
      }
      const request = {
        preset_id: selected.id, gpu_candidates: [...gpus], high_mem: high.checked,
        idle_seconds: idle.seconds(), ttl_seconds: ttl.seconds(),
      };
      const result = await startSlot(slot, request);
      onStart(slot, result, request);
      toast('启动请求已提交。');
      await refreshStatus();
    } catch (error) {
      toast(error.message, { kind: 'error' });
    } finally {
      pending = false;
      updateStatus(getSlot(slot).status);
    }
  }

  root.append(el('div', { class: 'launch-grid' },
    el('section', { class: 'card section-card' }, el('h2', {}, '工作负载'), choices,
      presets.length ? null : el('p', { class: 'muted' }, '没有可用预设。'), el('a', { class: 'btn', href: '#presets' }, icon('layers'), '管理预设')),
    el('section', { class: 'card section-card' },
      el('div', { class: 'stack' }, el('h2', {}, 'GPU 降级队列'), strategy, queue, available,
        el('p', { class: 'field-help' }, '按顺序分配，失败后尝试下一项。拖拽或使用 Alt + ↑ / ↓ 调整顺序。')),
      el('div', { class: 'stack' }, el('label', { class: 'check-row' }, high, 'High-RAM'), note),
      idle.root, ttl.root, el('div', { class: 'actions' }, resetTimes), message, launch)));
  if (presets.length) {
    const preset = presets.find(item => item.id === (draft.presetId ?? getSlot(slot).status?.default_preset_id)) ?? presets[0];
    radios.get(preset.id).checked = true;
    choose(preset);
    if (draft.presetId === preset.id) {
      gpus = [...draft.gpus];
      high.checked = draft.high;
      idle.set(draft.idle);
      ttl.set(draft.ttl);
      drawQueue();
    }
  }

  return { root, render: updateStatus, dispose() {
    if (selected) Object.assign(draft, { presetId: selected.id, gpus: [...gpus], high: high.checked,
      idle: idle.seconds(), ttl: ttl.seconds() });
  } };
}
