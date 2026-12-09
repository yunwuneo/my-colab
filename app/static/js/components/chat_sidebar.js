import { listConversations, updateConversation } from '../api.js';
import { button, el, icon, relative } from '../utils/format.js';
import { toast } from './toast.js';

const PAGE = 50;

function timeGroup(updated) {
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  if (updated * 1000 >= today.getTime()) return '今天';
  today.setDate(today.getDate() - 1);
  return updated * 1000 >= today.getTime() ? '昨天' : '更早';
}

export function chatSidebar({ create, remove, rename, close }) {
  const search = el('input', { type: 'search', maxlength: 200, placeholder: '搜索对话', 'aria-label': '搜索对话' });
  const list = el('div', { class: 'chat-conversations' });
  const count = el('p', { class: 'dim num' }, 'SQLite · —');
  const more = button('加载更多', () => load(true), { kind: 'btn-small btn-quiet' });
  const root = el('aside', { class: 'chat-sidebar', 'aria-label': '对话列表', id: 'chat-sidebar', tabindex: '-1' },
    el('div', { class: 'chat-sidebar-head' },
      el('div', { class: 'section-heading' }, el('h2', {}, '对话'), button('关闭对话栏', close, { kind: 'chat-close-sidebar btn-quiet', iconOnly: true, glyph: 'close' })),
      button('新建对话', create, { kind: 'btn-text', glyph: 'plus' }),
      el('div', { class: 'chat-search' }, icon('search'), search)),
    list, el('footer', { class: 'chat-sidebar-foot' }, count, more));
  more.hidden = true;
  let controller;
  let timer;
  let items = [];
  let total;
  let selected;
  let pending = false;

  function draw() {
    const groups = new Map([['今天', []], ['昨天', []], ['更早', []]]);
    for (const item of items) groups.get(timeGroup(item.updated_at)).push(item);
    const sections = [];
    for (const [name, group] of groups) {
      if (!group.length) continue;
      const heading = el('h3', {}, name);
      sections.push(el('section', { class: 'chat-conversation-group' }, heading, group.map(row)));
    }
    if (!sections.length) sections.push(el('p', { class: 'chat-list-empty dim' }, search.value ? '没有匹配的对话。' : '暂无对话。'));
    list.replaceChildren(...sections);
    more.hidden = items.length >= total;
    count.textContent = 'SQLite · ' + total + (search.value ? ' 条结果' : ' 个对话');
  }

  function row(item) {
    const link = el('a', { href: '#chat?id=' + encodeURIComponent(item.id), 'data-id': item.id,
      'aria-current': selected === item.id ? 'page' : null, title: item.title },
    el('strong', {}, item.title), el('small', { class: 'dim' }, item.last_message_preview || relative(item.updated_at)));
    link.addEventListener('click', close);
    const edit = button('重命名 ' + item.title, beginEdit, { glyph: 'edit', iconOnly: true, kind: 'btn-quiet' });
    const del = button('删除 ' + item.title, () => remove(item), { glyph: 'trash', iconOnly: true, kind: 'btn-quiet btn-stop' });
    const controls = el('div', { class: 'chat-conversation-actions' }, edit, del);
    const wrapper = el('div', { class: 'chat-conversation' }, link, controls);

    function beginEdit() {
      const input = el('input', { type: 'text', value: item.title, maxlength: 160, required: true, 'aria-label': '对话名称' });
      const save = el('button', { type: 'submit', class: 'btn btn-small btn-text' }, '保存');
      const end = () => { wrapper.replaceChildren(link, controls); edit.focus(); };
      const form = el('form', { class: 'chat-rename' }, input, save, button('取消', end, { kind: 'btn-small' }));
      form.addEventListener('submit', async event => {
        event.preventDefault();
        if (!input.value.trim()) return;
        save.disabled = true;
        try {
          const updated = await updateConversation(item.id, { title: input.value.trim() });
          rename(updated);
          const result = [...list.querySelectorAll('a[data-id]')].find(node => node.dataset.id === item.id);
          result?.focus();
        } catch (error) {
          toast(error.message, { kind: 'error' });
          save.disabled = false;
        }
      });
      input.addEventListener('keydown', event => {
        if (event.key === 'Escape' && !event.isComposing) { event.stopPropagation(); end(); }
      });
      wrapper.replaceChildren(form);
      input.focus();
      input.select();
    }

    return wrapper;
  }

  async function load(append = false) {
    if (append && pending) return;
    controller?.abort();
    const request = new AbortController();
    controller = request;
    pending = more.disabled = true;
    try {
      const result = await listConversations({ q: search.value.trim() || undefined,
        limit: PAGE, offset: append ? items.length : 0 }, request.signal);
      if (request.signal.aborted) return;
      items = append ? [...new Map([...items, ...result.items].map(item => [item.id, item])).values()] : result.items;
      total = result.total;
      draw();
    } catch (error) {
      if (!request.signal.aborted) list.replaceChildren(el('p', { class: 'critical' }, error.message),
        button('重试', () => load(), { kind: 'btn-small', glyph: 'refresh' }));
    } finally {
      if (request === controller) pending = more.disabled = false;
    }
  }

  search.addEventListener('input', () => {
    clearTimeout(timer);
    if (search.value.trim().length <= 200) timer = setTimeout(load, 250);
  });

  return {
    root, search, refresh: load,
    select(id) {
      selected = id;
      for (const link of list.querySelectorAll('a[data-id]')) {
        if (link.dataset.id === id) link.setAttribute('aria-current', 'page');
        else link.removeAttribute('aria-current');
      }
    },
    replace(updated) {
      const index = items.findIndex(item => item.id === updated.id);
      if (index >= 0) {
        items[index] = { ...items[index], ...updated };
        draw();
      }
    },
    dispose() { clearTimeout(timer); controller?.abort(); },
  };
}
