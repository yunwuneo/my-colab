import { el, gib, heading, numberText, speed, statusPill } from '../utils/format.js';
import { armCancel } from './telemetry_bar.js';

const STEPS = [
  ['ALLOCATING', '分配 GPU'], ['BOOTSTRAPPING', '初始化环境'], ['DOWNLOADING', '下载模型'],
  ['STARTING', '启动 ComfyUI'], ['READY', '通过健康检查'],
];

export function downloadRows(downloads = []) {
  return downloads.map(item => {
    const percent = Number.isFinite(item.percent) ? Math.max(0, Math.min(100, item.percent)) : null;
    const state = { downloading: '下载中', done: '完成', error: '失败', cached: '已缓存' };
    return el('div', { class: 'download-row' },
      el('p', { class: 'num' }, item.path),
      el('progress', { max: 100, value: percent, 'aria-label': item.path + ' 下载进度' }),
      el('div', { class: 'download-meta muted' },
        el('span', { class: 'num' }, gib(item.bytes_downloaded) + ' / ' + gib(item.total_bytes)),
        el('span', { class: 'num' }, speed(item.speed_bps) + (percent === null ? '' : ' · ' + numberText(percent, 1) + '%')),
        el('span', {}, state[item.state] ?? item.state)));
  });
}

export function pipelineSteps(state, slot = 'image') {
  const active = STEPS.findIndex(([value]) => value === state);
  return el('ol', { class: 'boot-stepper', 'aria-label': '启动步骤' }, STEPS.map(([key, label], index) =>
    el('li', { 'data-state': key, 'data-done': active > index, 'aria-current': active === index ? 'step' : null },
      el('span', { class: 'num', 'aria-hidden': 'true' }, active > index ? '✓' : '0' + (index + 1)),
      key === 'STARTING' && slot === 'text' ? '启动 llama.cpp' : label)));
}

export function bootPipeline(refreshStatus, terminal, slot) {
  const stepper = el('div');
  const detail = el('div', { class: 'actions' });
  const downloads = el('div', { class: 'stack' });
  const cancel = armCancel(refreshStatus, '取消启动', slot);
  const root = el('div', {}, heading('正在准备运行时', slot === 'text' ? '就绪后可进入对话。' : '就绪后可在独立标签页使用 ComfyUI。', null, 'h2'),
    el('div', { class: 'stack' },
      el('section', { class: 'card section-card stack' }, el('div', { class: 'section-heading' }, el('h2', {}, '启动进度'), cancel),
        stepper, detail, downloads),
      terminal.root));
  let lastStep;
  let lastJob;
  let lastDetail;

  return {
    root,
    render(status, requested) {
      const state = status.state;
      if (lastStep !== state) {
        lastStep = state;
        stepper.replaceChildren(pipelineSteps(state, slot));
      }
      const gpu = status.session?.gpu;
      const earlier = requested?.gpu_candidates?.[0];
      const text = earlier && gpu && earlier !== gpu ? 'GPU 降级 · ' + earlier + ' → ' + gpu
        : gpu ? '候选 GPU · ' + gpu : '等待 Colab 分配 GPU';
      if (lastDetail !== text + state) {
        lastDetail = text + state;
        detail.replaceChildren(statusPill(state), el('span', { class: 'num muted' }, text));
      }
      const job = status.job;
      if (lastJob !== job) {
        lastJob = job;
        downloads.replaceChildren(...downloadRows(job?.downloads),
          ...(job?.error ? [el('p', { class: 'critical' }, job.error)] : []));
      }
      cancel.hidden = state === 'STOPPING';
    },
  };
}
