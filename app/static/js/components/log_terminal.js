import { fetchLogs } from '../api.js';
import { button, el, selectControl } from '../utils/format.js';
import { toast } from './toast.js';

const CAPACITY = 3000;

function buffer() {
  return { lines: new Array(CAPACITY), count: 0, head: 0, partial: '', offset: 0, ready: false, busy: false, queued: [] };
}

function clear(data) {
  data.lines = new Array(CAPACITY);
  data.count = data.head = data.offset = 0;
  data.partial = '';
}

function level(line) {
  if (line.startsWith('{')) {
    try {
      const value = JSON.parse(line)?.level;
      if (typeof value === 'string') {
        if (/^(error|critical|fatal)$/i.test(value)) return 'error';
        if (/^(warn|warning)$/i.test(value)) return 'warn';
        return 'info';
      }
    } catch { /* Unstructured worker logs still use text matching. */ }
  }
  if (/\b(error|critical|traceback|exception|failed)\b/i.test(line)) return 'error';
  if (/\b(warn|warning)\b/i.test(line)) return 'warn';
  return 'info';
}

function append(data, chunk, fromFetch) {
  if (chunk.next_offset < data.offset && !chunk.reset) return;
  const text = chunk.text ?? '';
  if (chunk.reset) clear(data);
  else if (chunk.offset < data.offset) {
    if (chunk.next_offset <= data.offset) return;
    // Read from the exact cursor because the server may redact part of a chunk.
    return false;
  } else if (chunk.offset > data.offset) {
    if (!fromFetch) return false;
    data.partial = '';
  }
  const lines = (data.partial + text).split('\n');
  data.partial = lines.pop().slice(-32768);
  for (const line of lines) {
    data.lines[data.head] = line.replace(/\r$/, '');
    data.head = (data.head + 1) % CAPACITY;
    data.count = Math.min(data.count + 1, CAPACITY);
  }
  data.offset = chunk.next_offset;
  return true;
}

function lines(data) {
  const ordered = [];
  const start = (data.head - data.count + CAPACITY) % CAPACITY;
  for (let i = 0; i < data.count; i++) ordered.push(data.lines[(start + i) % CAPACITY]);
  if (data.partial) ordered.push(data.partial);
  return ordered;
}

export function logTerminal(slot = 'image') {
  const definitions = [['bootstrap', '初始化'], slot === 'text' ? ['llama', 'llama.cpp'] : ['comfyui', 'ComfyUI'],
    ['watchdog', '看门狗'], ['control', '控制面']];
  const streams = new Map(definitions.map(([name]) => [name, buffer()]));
  let active = 'bootstrap';
  let runID;
  let scheduled = false;
  let generation = 0;
  const output = el('div', { class: 'terminal num', role: 'region', 'aria-label': '日志输出', tabindex: '0' });
  const text = el('pre', {}, '正在等待日志…');
  output.append(text);
  const stream = selectControl(definitions, '日志流', active);
  const severity = selectControl([['', '全部级别'], ['info', '信息'], ['warn', '警告'], ['error', '错误']], '日志级别');
  const search = el('input', { type: 'search', placeholder: '过滤日志', 'aria-label': '日志关键词' });
  const follow = el('input', { type: 'checkbox', checked: true });
  const following = el('label', { class: 'check-row' }, follow, '跟随滚动');
  const status = el('p', { class: 'dim', role: 'status', hidden: true });
  const copy = button('复制日志', async () => {
    try {
      await navigator.clipboard.writeText(filtered().join('\n'));
      toast('已复制当前过滤后的日志。');
    } catch { toast('无法访问剪贴板。', { kind: 'error' }); }
  }, { glyph: 'copy', kind: 'btn-small' });
  const root = el('div', { class: 'stack' }, el('div', { class: 'actions terminal-toolbar' }, stream, severity, search, copy),
    following, status, output);

  function filtered() {
    const needle = search.value.toLocaleLowerCase();
    return lines(streams.get(active)).filter(line =>
      (!severity.value || level(line) === severity.value) && (!needle || line.toLocaleLowerCase().includes(needle)));
  }

  function render() {
    const previous = output.scrollTop;
    const visible = filtered();
    if (!visible.length) text.textContent = streams.get(active).ready ? '暂无符合条件的日志。' : '正在等待日志…';
    else text.replaceChildren(...visible.map(line => el('span', { 'data-level': level(line) }, line + '\n')));
    if (follow.checked) output.scrollTop = output.scrollHeight;
    else output.scrollTop = previous;
  }

  function requestRender() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(() => {
      scheduled = false;
      if (root.isConnected) render();
    });
  }

  async function fetchStream(name) {
    const data = streams.get(name);
    if (data.busy) return;
    data.busy = true;
    const started = generation;
    try {
      let pages = 0;
      let chunk;
      do {
        chunk = await fetchLogs(name, data.offset, 32768, slot);
        if (started !== generation && name !== 'control') return;
        append(data, chunk, true);
      } while (!chunk.eof && ++pages < 12);
      data.ready = true;
      if (chunk.eof) {
        const pending = data.queued.splice(0);
        for (const item of pending) {
          if (item.reset && item.next_offset <= data.offset) continue;
          if (append(data, item) === false) data.queued.push(item);
        }
      }
      if (active === name) status.hidden = true;
    } catch (error) {
      if (active === name && root.isConnected) {
        status.textContent = error.message;
        status.hidden = false;
      }
    } finally {
      data.busy = false;
      if (active === name) requestRender();
    }
  }

  stream.addEventListener('change', () => {
    active = stream.value;
    status.hidden = true;
    render();
    void fetchStream(active);
  });
  severity.addEventListener('change', () => render());
  search.addEventListener('input', () => render());
  follow.addEventListener('change', () => { if (follow.checked) render(); });
  output.addEventListener('scroll', () => {
    if (output.scrollHeight > output.clientHeight) {
      follow.checked = output.scrollHeight - output.scrollTop - output.clientHeight < 35;
    }
  }, { passive: true });

  return {
    root,
    load: () => fetchStream(active),
    run(id) {
      if (runID === id) return;
      runID = id;
      generation++;
      for (const [name, value] of streams) {
        if (name !== 'control') streams.set(name, { ...buffer(), ready: false });
        else value.queued.length = 0;
      }
      if (root.isConnected) { requestRender(); void fetchStream(active); }
    },
    ingest(chunk) {
      const data = streams.get(chunk.stream);
      if (!data || (chunk.stream !== 'control' && runID !== chunk.run_id)) return;
      if (!data.ready || data.busy || append(data, chunk) === false) {
        data.queued.push(chunk);
        if (data.queued.length > 64) data.queued.shift();
        if (root.isConnected && active === chunk.stream) void fetchStream(active);
      } else if (active === chunk.stream) requestRender();
    },
  };
}
