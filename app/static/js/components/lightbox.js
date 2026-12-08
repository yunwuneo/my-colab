import { api } from '../api.js';
import { confirmAction, dialog } from '../utils/a11y.js';
import {
  artifactFile, button, detailList, el, gib, numberText, resolution, timestamp,
} from '../utils/format.js';
import { toast } from './toast.js';

function promptText(data) {
  if (typeof data.metadata?.prompt === 'string') return data.metadata.prompt;
  if (data.metadata?.prompt && typeof data.metadata.prompt === 'object') {
    const inputs = Object.values(data.metadata.prompt).flatMap(node => {
      const values = node?.inputs ?? {};
      return ['text', 'prompt', 'clip_l', 't5xxl'].map(key => values[key]).filter(value => typeof value === 'string' && value.trim());
    });
    if (inputs.length) return [...new Set(inputs)].join('\n\n');
  }
  return data.prompt_summary ?? '';
}

function exportWorkflow(item, workflow) {
  const content = new Blob([JSON.stringify(workflow, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(content);
  const link = el('a', { href: url, download: item.filename.replace(/\.[^.]*$/, '') + '.workflow.json' });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function openLightbox(artifacts, initialIndex, onDelete) {
  let items = [...artifacts];
  let cursor = initialIndex;
  let request;
  let infoVisible = true;
  let actual = false;
  const panel = dialog('出图预览', 'lightbox');
  const media = el('div', { class: 'lightbox-media', tabindex: '0', 'aria-label': '媒体预览' });
  const info = el('aside', { class: 'lightbox-info stack', 'aria-label': '出图信息' });
  const layout = el('div', { class: 'lightbox-layout' }, media, info);
  const count = el('span', { class: 'num dim' });
  const download = el('a', { class: 'btn btn-small', download: '' }, '下载文件');
  const previous = button('上一张', () => move(-1), { glyph: 'arrow-left', iconOnly: true });
  const next = button('下一张', () => move(1), { glyph: 'arrow-right', iconOnly: true });
  const infoToggle = button('信息', toggleInfo, { kind: 'btn-small' });
  const zoom = button('适应窗口', toggleZoom, { kind: 'btn-small' });
  const remove = button('删除', () => {
    const item = items[cursor];
    confirmAction({
      title: '删除本地文件？', label: '确认删除',
      message: el('p', {}, '将从本地画廊删除 ', el('strong', {}, item.filename), '。此操作不可撤销。'),
      action: async () => {
        await api('/outputs/' + encodeURIComponent(item.id), { method: 'DELETE' });
        items = items.filter(other => other.id !== item.id);
        onDelete?.([item.id]);
        toast('已删除本地文件。');
        if (!items.length) panel.close();
        else {
          cursor = Math.min(cursor, items.length - 1);
          show();
        }
      },
    });
  }, { glyph: 'trash', kind: 'btn-small btn-stop' });
  const controls = el('div', { class: 'actions' }, previous, count, next, zoom, infoToggle, download, remove);
  panel.body.append(layout, controls);
  panel.root.addEventListener('close', () => request?.abort(), { once: true });

  function move(delta) {
    const destination = cursor + delta;
    if (destination < 0 || destination >= items.length) return;
    cursor = destination;
    show();
  }

  function toggleZoom() {
    if (zoom.disabled) return;
    actual = !actual;
    media.dataset.zoom = actual ? 'actual' : 'fit';
    zoom.textContent = actual ? '100%' : '适应窗口';
    zoom.setAttribute('aria-pressed', String(actual));
    media.scrollTo(0, 0);
  }

  function toggleInfo() {
    infoVisible = !infoVisible;
    info.hidden = !infoVisible;
    layout.dataset.info = infoVisible ? 'shown' : 'hidden';
    infoToggle.setAttribute('aria-pressed', String(infoVisible));
  }

  function drawInfo(item, loading, failed = false) {
    const prompt = promptText(item);
    const workflow = item.metadata?.workflow;
    const hasWorkflow = workflow !== null && workflow !== undefined;
    info.replaceChildren(
      el('h3', {}, item.filename),
      detailList([
        ['分辨率', el('span', { class: 'num' }, resolution(item))],
        ['大小', el('span', { class: 'num' }, item.size_bytes < 1024 ** 3 ? numberText(item.size_bytes / 1024 ** 2, 2) + ' MiB' : gib(item.size_bytes))],
        ['同步时间', el('time', { class: 'num' }, timestamp(item.created_at))],
        ['会话', el('code', { class: 'num' }, item.session_id)],
      ]),
      el('div', { class: 'actions' },
        button('复制 Prompt', async () => {
          try { await navigator.clipboard.writeText(prompt); toast('已复制 Prompt。'); }
          catch { toast('无法访问剪贴板。', { kind: 'error' }); }
        }, { glyph: 'copy', kind: 'btn-small', disabled: !prompt }),
        button('Workflow JSON', () => exportWorkflow(item, workflow),
          { glyph: 'download', kind: 'btn-small', disabled: !hasWorkflow })),
      el('h3', {}, 'Prompt'),
      el('pre', { class: 'num muted' }, prompt || (loading ? '正在读取元数据…' : failed ? '元数据读取失败。' : '此文件没有 Prompt 元数据。')),
    );
  }

  async function show() {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    const item = items[cursor];
    panel.titleNode.textContent = item.filename;
    count.textContent = (cursor + 1) + ' / ' + items.length;
    previous.disabled = cursor === 0;
    next.disabled = cursor === items.length - 1;
    zoom.disabled = item.kind !== 'image';
    actual = false;
    media.dataset.zoom = 'fit';
    zoom.textContent = '适应窗口';
    zoom.setAttribute('aria-pressed', 'false');
    const src = artifactFile(item);
    download.href = src + '?download=1';
    download.hidden = item.kind === 'audio';
    if (item.kind === 'audio') {
      media.replaceChildren(el('div', { class: 'card section-card stack audio-download' },
        el('p', {}, '音频文件请下载到本地播放。'),
        el('a', { class: 'btn btn-primary', href: download.href, download: '' }, '下载音频')));
    } else {
      const content = item.kind === 'image' ? el('img', { src, alt: item.filename })
        : el('video', { src, controls: true, preload: 'metadata' });
      content.addEventListener('error', () => {
        if (media.contains(content)) media.replaceChildren(el('p', { class: 'muted' }, '无法预览此文件。'));
      });
      media.replaceChildren(content);
    }
    drawInfo(item, true);
    try {
      const detail = await api('/outputs/' + encodeURIComponent(item.id), { signal: controller.signal });
      if (request === controller && panel.root.open) drawInfo(detail, false);
    } catch (error) {
      if (error.name !== 'AbortError' && request === controller && panel.root.open) drawInfo(item, false, true);
    }
  }

  panel.root.addEventListener('keydown', event => {
    if (event.altKey || event.ctrlKey || event.metaKey || ['VIDEO', 'AUDIO', 'INPUT'].includes(event.target.tagName)) return;
    if (event.key === 'ArrowLeft') { event.preventDefault(); move(-1); }
    else if (event.key === 'ArrowRight') { event.preventDefault(); move(1); }
    else if (event.key.toLowerCase() === 'i') toggleInfo();
    else if (event.key.toLowerCase() === 'z') toggleZoom();
  });
  infoToggle.setAttribute('aria-pressed', 'true');
  panel.open(media);
  void show();
}
