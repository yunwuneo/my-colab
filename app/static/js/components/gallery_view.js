import { api, post } from '../api.js';
import { confirmAction } from '../utils/a11y.js';
import { artifactThumb, button, el, heading, icon, resolution, selectControl, timestamp } from '../utils/format.js';
import { openLightbox } from './lightbox.js';
import { toast } from './toast.js';

const PAGE_SIZE = 48;
const BY_NAME = new Intl.Collator('zh-CN', { numeric: true, sensitivity: 'base' });

export function galleryView(onDelete) {
  const root = el('div');
  const badge = el('span', { class: 'pill pill-zero num' }, '0 CU');
  const search = el('input', { type: 'search', class: 'gallery-search', 'aria-label': '搜索出图', placeholder: '搜索文件名或 Prompt', maxlength: 200 });
  const kind = selectControl([['', '全部格式'], ['image', '图片'], ['video', '视频'], ['audio', '音频']], '文件类型');
  const sort = selectControl([['newest', '最新同步'], ['oldest', '最早同步'], ['name', '文件名'], ['size', '文件大小']], '排序');
  const layout = selectControl([['grid', '网格'], ['session', '按会话分组']], '画廊布局');
  const session = selectControl([['', '所有会话']], '会话筛选');
  const count = el('p', { class: 'num dim', role: 'status' });
  const content = el('div', { class: 'stack' });
  const selectMode = button('多选', () => {
    selecting = !selecting;
    selectMode.textContent = selecting ? '退出多选' : '多选';
    selectMode.setAttribute('aria-pressed', String(selecting));
    if (!selecting) selected.clear();
    render();
  });
  const selectVisible = button('选择可见文件', () => {
    selected = new Set(filtered().slice(0, shown).slice(0, 200).map(item => item.id));
    render();
  }, { kind: 'btn-small' });
  const deleteSelected = button('删除所选', showBatchDelete, { glyph: 'trash', kind: 'btn-small btn-stop' });
  const selectedSummary = el('span', { class: 'num dim' });
  const batch = el('div', { class: 'actions', hidden: true }, selectedSummary, selectVisible, deleteSelected);
  const more = button('加载更多', () => { shown += PAGE_SIZE; ensure(); }, { kind: 'btn-quiet' });
  let controller;
  let searchTimer;
  let loadError;
  let pending = false;
  let selecting = false;
  let selected = new Set();
  let items = [];
  let shown = PAGE_SIZE;
  let total;
  let knownSessions = new Map();

  root.append(heading('离线画廊', '浏览与管理已同步到本机的出图。', badge),
    el('div', { class: 'stack' }, el('div', { class: 'gallery-tools' }, search, kind, session, sort, layout),
      el('div', { class: 'section-heading' }, count, selectMode), batch, content, el('div', { class: 'actions' }, more)));
  selectMode.setAttribute('aria-pressed', 'false');

  function filtered() {
    const results = items.slice();
    if (sort.value === 'oldest') results.reverse();
    else if (sort.value === 'name') results.sort((a, b) => BY_NAME.compare(a.filename, b.filename));
    else if (sort.value === 'size') results.sort((a, b) => b.size_bytes - a.size_bytes);
    return results;
  }

  function render() {
    const results = filtered().slice(0, shown);
    const groups = new Map();
    for (const item of results) {
      const key = layout.value === 'session' ? item.session_id : '';
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(item);
    }
    const sorting = pending && sort.value !== 'newest' && items.length < (total ?? Infinity);
    count.textContent = sorting ? '正在排序' : total === undefined ? '正在查询文件' : results.length + ' / ' + total + ' 个文件';
    batch.hidden = !selecting;
    selectedSummary.textContent = '已选择 ' + selected.size;
    deleteSelected.disabled = !selected.size;
    selectVisible.disabled = !results.length;
    more.hidden = (total ?? 0) <= results.length || Boolean(loadError);
    more.disabled = pending;
    content.setAttribute('aria-busy', String(pending));
    content.replaceChildren();
    if (loadError) {
      content.append(el('div', { class: 'card empty' }, icon('warning'), el('p', {}, loadError),
        button('重试', ensure, { glyph: 'refresh' })));
    } else if (sorting || (!results.length && pending)) {
      const ghosts = Array.from({ length: 8 }, () => el('div', { class: 'skeleton gallery-skeleton', 'aria-hidden': 'true' }));
      content.append(el('div', { class: 'gallery-grid' }, ghosts));
      return;
    } else if (!results.length) {
      content.append(el('div', { class: 'card empty' }, icon('image'),
        el('h2', {}, search.value || kind.value || session.value ? '未找到匹配文件' : '暂无出图'),
        el('p', { class: 'muted' }, '同步到本机的文件将显示在这里。')));
    }
    for (const [key, group] of groups) {
      const grid = el('div', { class: 'gallery-grid' }, group.map(item => card(item, results)));
      content.append(key ? el('section', { class: 'stack' },
        el('h2', {}, '会话 ', el('span', { class: 'num' }, key.slice(0, 8)),
          ' · ', el('span', { class: 'num dim' }, timestamp(knownSessions.get(key)))),
        grid) : grid);
    }
  }

  function setSelected(input, item) {
    if (input.checked && selected.size >= 200) {
      input.checked = false;
      toast('每次最多选择 200 个文件。', { kind: 'warning' });
    } else if (input.checked) selected.add(item.id);
    else selected.delete(item.id);
    selectedSummary.textContent = '已选择 ' + selected.size;
    deleteSelected.disabled = !selected.size;
  }

  function card(item, order) {
    const control = el('button', { class: 'artifact-open', type: 'button', title: item.filename },
      artifactThumb(item), el('span', { class: 'artifact-caption' }, el('strong', {}, item.filename),
        el('span', { class: 'num dim' }, resolution(item) + ' · ' + timestamp(item.created_at))));
    const select = el('input', { type: 'checkbox', 'aria-label': '选择 ' + item.filename, checked: selected.has(item.id) });
    select.addEventListener('change', () => setSelected(select, item));
    const label = el('label', { class: 'artifact-select', hidden: !selecting }, select);
    control.addEventListener('click', () => {
      if (selecting) { select.checked = !select.checked; setSelected(select, item); }
      else openLightbox(order, order.indexOf(item), removed);
    });
    return el('article', { class: 'card artifact-card' }, control, label);
  }

  function updateSessions(batchItems) {
    let changed = false;
    for (const item of batchItems) {
      if (!knownSessions.has(item.session_id)) changed = true;
      knownSessions.set(item.session_id, Math.max(knownSessions.get(item.session_id) ?? 0, item.created_at));
    }
    if (!changed) return;
    const value = session.value;
    session.replaceChildren(el('option', { value: '' }, '所有会话'),
      ...[...knownSessions].map(([id]) => el('option', { value: id }, '会话 ' + id.slice(0, 8))));
    session.value = value;
  }

  async function ensure() {
    if (pending && controller && !controller.signal.aborted) return;
    const started = new AbortController();
    controller = started;
    pending = true;
    loadError = undefined;
    render();
    try {
      while (total === undefined || (items.length < total && (sort.value !== 'newest' || items.length < shown))) {
        const params = new URLSearchParams({ limit: sort.value === 'newest' ? PAGE_SIZE : 200, offset: items.length });
        if (search.value.trim()) params.set('q', search.value.trim());
        if (kind.value) params.set('kind', kind.value);
        if (session.value) params.set('session_id', session.value);
        const page = await api('/outputs?' + params, { signal: started.signal });
        if (started.signal.aborted) return;
        total = page.total;
        items.push(...page.items);
        updateSessions(page.items);
        if (!page.items.length) break;
      }
    } catch (error) {
      if (error.name !== 'AbortError' && controller === started) loadError = error.message;
    } finally {
      if (controller === started) {
        pending = false;
        if (!started.signal.aborted) render();
      }
    }
  }

  function reload() {
    controller?.abort();
    selected.clear();
    items = [];
    total = undefined;
    shown = PAGE_SIZE;
    void ensure();
  }

  function removed(ids) {
    controller?.abort();
    for (const id of ids) selected.delete(id);
    items = [];
    total = undefined;
    onDelete(ids);
    void ensure();
  }

  function showBatchDelete() {
    const ids = [...selected];
    if (!ids.length) return;
    confirmAction({
      title: '批量删除出图', label: '确认删除',
      message: el('p', {}, '将从本地画廊删除 ', el('span', { class: 'num' }, ids.length), ' 个文件。此操作不可撤销。'),
      action: async () => {
        const result = await post('/outputs/batch-delete', { ids });
        removed([...result.deleted, ...result.missing]);
        toast('已删除 ' + result.deleted.length + ' 个文件。');
      },
    });
  }

  search.addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(reload, 280);
  });
  kind.addEventListener('change', reload);
  session.addEventListener('change', reload);
  sort.addEventListener('change', () => {
    shown = PAGE_SIZE;
    if (pending) reload();
    else void ensure();
  });
  layout.addEventListener('change', render);
  void ensure();

  return {
    root,
    newArtifact() { if (!selecting && !pending && shown === PAGE_SIZE && !root.querySelector('button:focus')) reload(); },
    dispose() { controller?.abort(); clearTimeout(searchTimer); },
  };
}
