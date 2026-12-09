import { createConversation, deleteConversation, getConversation, updateConversation } from '../api.js';
import { cancelQueuedChat, queueChat, queuedChat } from '../chat_queue.js';
import { activeChat, generateChat, stopChat, subscribeChat } from '../chat_stream.js';
import { current, getSlot } from '../store.js';
import { announce, confirmAction, trackLayer } from '../utils/a11y.js';
import { button, el, icon, provisioning, running } from '../utils/format.js';
import { chatMessage } from './chat_message.js';
import { openChatSettings } from './chat_settings.js';
import { chatSidebar } from './chat_sidebar.js';
import { canStartText, chatStatusBar, startText } from './chat_status_bar.js';
import { toast, withButton } from './toast.js';

const drafts = new Map();
const draftListeners = new Set();
const queueListeners = new Set();
let lastId;
let preparing = false;
const PAGE = 100;

function saveDraft(id, value, notify = false) {
  const key = id ?? '';
  if (value) drafts.set(key, value);
  else drafts.delete(key);
  if (notify) for (const listener of draftListeners) listener(key);
}

function restoreDraft(id, content, message) {
  const newer = drafts.get(id);
  saveDraft(id, newer ? content + '\n\n' + newer : content, true);
  if (message) toast(message, { kind: 'warning' });
}

function conversationHash(id) { return '#chat?id=' + encodeURIComponent(id); }

export function chatView({ refreshStatus, onStart }) {
  const root = el('div', { class: 'chat-shell', 'data-slot': 'text' });
  const overlay = el('div', { class: 'chat-overlay', hidden: true });
  const main = el('section', { class: 'chat-main', 'aria-label': '文本对话' });
  const log = el('div', { class: 'chat-log', role: 'log', 'aria-live': 'off', tabindex: '0', 'aria-label': '消息记录' });
  const thread = el('div', { class: 'chat-thread' });
  const messages = el('div', { class: 'chat-messages' });
  const title = el('h1', { class: 'sr-only' }, '文本对话');
  const empty = el('div', { class: 'chat-empty' });
  const older = button('加载更早消息', () => void history(true), { kind: 'btn-small btn-quiet', glyph: 'up' });
  const jump = button('回到底部', toBottom, { glyph: 'arrow-down', kind: 'chat-jump' });
  older.hidden = jump.hidden = true;
  thread.append(title, older, empty, messages);
  log.append(thread);

  const textarea = el('textarea', { rows: 1, maxlength: 200000, 'aria-label': '消息',
    placeholder: '输入消息', 'enterkeyhint': 'send' });
  const grow = el('div', { class: 'composer-grow', 'data-replicated-value': '' }, textarea);
  const thinking = button('思考', toggleThinking, { kind: 'btn-small btn-quiet', glyph: 'thought' });
  const summary = el('span', { class: 'composer-sampling dim num' });
  const send = el('button', { class: 'btn btn-text', type: 'submit' }, icon('send'), '发送');
  const stop = button('停止生成', event => withButton(event, stopSelected), { glyph: 'stop', kind: 'btn-stop' });
  const queuedLabel = el('span');
  const queuedLink = el('a', { class: 'btn btn-small btn-quiet', hidden: true }, '查看会话');
  const banner = el('div', { class: 'composer-banner', hidden: true }, queuedLabel, queuedLink,
    button('取消排队', () => cancelQueuedChat(queuedChat()?.id === id ? '待发消息已退回输入框。' : '待发消息已退回原会话输入框。'),
      { kind: 'btn-small' }));
  const composer = el('form', { class: 'chat-composer' }, banner, grow,
    el('div', { class: 'composer-tools' }, thinking, summary, send, stop));
  const statusBar = chatStatusBar({ openSidebar, openSettings, refresh: refreshStatus, onStart,
    onCancel: () => { if (queuedChat()) cancelQueuedChat('启动已取消，待发消息已退回输入框。'); },
    changed: () => { render(); syncRemote(); },
  });
  const sidebar = chatSidebar({ create: () => void newChat(), remove: removeChat, rename: saved, close: closeSidebar });
  const layout = el('div', { class: 'chat-scroll-area' }, log, jump);
  main.append(statusBar.root, layout, composer);
  root.append(sidebar.root, overlay, main);

  const rows = new Map();
  const narrow = matchMedia('(max-width: 899px)');
  let id;
  let conversation;
  let items = [];
  let more = false;
  let selected = false;
  let historyController;
  let settingsClose;
  let disposed = false;
  let loading = false;
  let historyError;
  let releaseSidebar;
  let composing = false;
  let compositionEndedAt = -Infinity;
  let pinned = true;
  let frame = null;
  let writing = false;
  let finalReply;
  let localResult;
  let remoteKey;
  let remotePollAt = 0;
  let renderEmptyKey;
  let preparingHere = false;
  let thinkingPending = false;

  function mirror() { grow.dataset.replicatedValue = textarea.value; }
  function draftChanged(key) {
    if ((id ?? '') !== key) return;
    textarea.value = drafts.get(key) ?? '';
    mirror();
    syncComposer();
  }
  function queueChanged() {
    if (disposed) return;
    statusBar.render(finalReply, queuedChat(), !preparingHere && (!id || Boolean(conversation)));
    syncComposer();
  }
  draftListeners.add(draftChanged);
  queueListeners.add(queueChanged);
  textarea.addEventListener('input', () => {
    saveDraft(id, textarea.value);
    mirror();
    syncComposer();
  });
  const inIme = event => composing || event.isComposing || event.keyCode === 229 ||
    performance.now() - compositionEndedAt < 50;
  textarea.addEventListener('compositionstart', () => { composing = true; });
  textarea.addEventListener('compositionend', () => {
    composing = false;
    compositionEndedAt = performance.now();
  });
  textarea.addEventListener('keydown', event => {
    if (inIme(event)) return;
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      if (!send.disabled) composer.requestSubmit(send);
    }
  });
  root.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !event.defaultPrevented && !inIme(event) && !releaseSidebar && !stop.hidden) {
      event.preventDefault();
      void stopSelected().catch(error => toast(error.message, { kind: 'error' }));
    }
  });
  composer.addEventListener('submit', event => { event.preventDefault(); void submit(); });
  overlay.addEventListener('click', closeSidebar);
  narrow.addEventListener('change', closeSidebar);
  log.addEventListener('wheel', event => {
    if (event.deltaY < 0 && log.scrollTop > 0) pinned = false;
  }, { passive: true });
  log.addEventListener('scroll', () => {
    const gap = log.scrollHeight - log.scrollTop - log.clientHeight;
    if (gap <= 16) { pinned = true; jump.hidden = true; }
    else if (!writing) { pinned = false; jump.hidden = false; }
  }, { passive: true });

  function toBottom() {
    pinned = true;
    log.scrollTop = log.scrollHeight;
    jump.hidden = true;
  }
  function afterContent() {
    if (pinned) toBottom();
    else jump.hidden = log.scrollHeight - log.scrollTop - log.clientHeight < 16;
  }

  function openSidebar() {
    if (!narrow.matches || releaseSidebar) return;
    overlay.hidden = false;
    root.dataset.sidebar = 'open';
    main.inert = true;
    statusBar.sidebar.setAttribute('aria-expanded', 'true');
    releaseSidebar = trackLayer(sidebar.root, closeSidebar, sidebar.search, statusBar.sidebar);
  }
  function closeSidebar() {
    if (!releaseSidebar) return;
    delete root.dataset.sidebar;
    main.inert = false;
    overlay.hidden = true;
    statusBar.sidebar.setAttribute('aria-expanded', 'false');
    releaseSidebar();
    releaseSidebar = null;
  }

  function matchingPreset() {
    const presetId = conversation?.preset_id ?? getSlot('text').status?.session?.preset_id;
    return current().presets?.find(item => item.id === presetId) ?? statusBar.selected();
  }
  function saved(updated) {
    if (updated.id === id) conversation = updated;
    sidebar.replace(updated);
    render();
  }
  async function makeConversation() {
    const runtime = getSlot('text').status?.session?.preset_id;
    const wanted = current().presets?.find(item => item.id === runtime) ?? statusBar.selected();
    return createConversation(wanted ? { preset_id: wanted.id, system_prompt: wanted.llama?.system_prompt ?? '' } : undefined);
  }

  function select(next, known) {
    if (selected && next === id) return;
    selected = true;
    historyController?.abort();
    settingsClose?.();
    id = next;
    if (id) lastId = id;
    conversation = known;
    items = [];
    more = false;
    historyError = null;
    loading = Boolean(next && !known);
    localResult = null;
    remoteKey = null;
    finalReply = null;
    pinned = true;
    sidebar.select(id);
    draftChanged(id ?? '');
    render();
    if (id && !known) void history();
  }
  function navigate(next, known) {
    select(next, known);
    if (next) location.hash = conversationHash(next);
    else if (location.hash !== '#chat') location.hash = '#chat';
  }

  async function newChat({ migrateDraft = false } = {}) {
    if (preparing) return;
    preparing = preparingHere = true;
    render();
    try {
      const created = await makeConversation();
      if (disposed) return;
      if (migrateDraft && id == null) {
        const pendingDraft = drafts.get('') || textarea.value;
        if (pendingDraft) {
          drafts.delete('');
          drafts.set(created.id, pendingDraft);
        }
      }
      closeSidebar();
      navigate(created.id, created);
      await sidebar.refresh();
      textarea.focus();
      announce('已创建对话。');
      return created;
    } catch (error) { toast(error.message, { kind: 'error' }); }
    finally { preparing = preparingHere = false; if (!disposed) render(); }
  }

  function removeChat(target, onDeleted) {
    confirmAction({ title: '删除对话？', label: '确认删除',
      message: el('p', {}, '将永久删除「', el('strong', {}, target.title), '」及其消息。'),
      action: async () => {
        await deleteConversation(target.id);
        if (queuedChat()?.id === target.id) cancelQueuedChat();
        drafts.delete(target.id);
        if (lastId === target.id) lastId = null;
        onDeleted?.();
        if (id === target.id) navigate(null);
        await sidebar.refresh();
        announce('对话已删除。');
      },
    });
  }

  async function history(olderPage = false) {
    if (!id || (olderPage && (!items.length || older.disabled))) return;
    historyController?.abort();
    const controller = new AbortController();
    historyController = controller;
    const key = id;
    const revision = localResult;
    const previousHeight = log.scrollHeight;
    const previousTop = log.scrollTop;
    loading = !conversation;
    older.disabled = true;
    try {
      const result = await getConversation(key, {
        limit: olderPage || !items.length ? PAGE : Math.max(PAGE, items.length),
        before_seq: olderPage ? items[0].seq : undefined,
      }, controller.signal);
      if (controller.signal.aborted || key !== id || revision !== localResult) return;
      conversation = result.conversation;
      if (olderPage) {
        items = [...new Map([...result.messages, ...items].map(item => [item.seq, item])).values()].sort((a, b) => a.seq - b.seq);
      } else {
        items = result.messages;
        if (!localResult?.meta || items.some(item => item.id === localResult.meta.message_id && item.status !== 'streaming')) localResult = null;
      }
      more = result.has_more;
      finalReply = [...items].reverse().find(item => Number.isFinite(item.tokens_per_second));
      historyError = null;
      render();
      if (olderPage) requestAnimationFrame(() => { log.scrollTop = previousTop + log.scrollHeight - previousHeight; });
    } catch (error) {
      if (!controller.signal.aborted) {
        historyError = error.message;
        if (conversation) toast(error.message, { kind: 'error' });
      }
    } finally {
      if (historyController === controller && !controller.signal.aborted) {
        loading = false;
        older.disabled = false;
        render();
      }
    }
  }

  function remoteId() { return statusBar.remoteGeneration()?.conversation_id; }
  function canGenerate() {
    return statusBar.ready() && !preparing && !activeChat() && !remoteId() &&
      getSlot('text').status?.state !== 'BUSY';
  }

  async function submit() {
    const content = textarea.value;
    if (!content.trim() || send.disabled || preparing || composing) return;
    const origin = id;
    const selection = statusBar.selected();
    const request = statusBar.request();
    const start = canStartText(selection);
    const queue = !canGenerate();
    let target = conversation;
    const thinkingValue = target?.enable_thinking;
    preparing = preparingHere = true;
    if (drafts.get(origin ?? '') === content || !drafts.has(origin ?? '')) saveDraft(origin, '', true);
    render();
    try {
      if (!target) {
        target = await makeConversation();
        if (!disposed && id === origin) {
          navigate(target.id, target);
          void sidebar.refresh();
        }
      }
      if (queue) {
        const wait = { id: target.id, content, thinking: thinkingValue, starting: start,
          runId: start ? null : getSlot('text').status?.run_id,
          changed: () => { for (const listener of queueListeners) listener(); },
          restore: (message, options) => restoreDraft(target.id, content,
            options?.notified && draftListeners.size ? undefined : message) };
        queueChat(wait);
        if (start) {
          try {
            const result = await startText(request, onStart, refreshStatus);
            wait.runId = result.run_id;
          } catch (failure) {
            if (queuedChat() === wait) cancelQueuedChat(failure.message);
            return;
          } finally { wait.starting = false; }
        }
      } else {
        const generation = generateChat(target.id, { content, enableThinking: thinkingValue });
        void generation.then(result => {
          if (!result.meta) restoreDraft(target.id, content, !draftListeners.size ? result.failure?.message : undefined);
        }).catch(failure => restoreDraft(target.id, content, failure.message));
      }
    } catch (error) {
      restoreDraft(target?.id ?? origin ?? '', content, error.message);
    } finally {
      preparing = preparingHere = false;
      if (!disposed) render();
    }
  }

  async function replaceMessage(action, message, content) {
    if (!canGenerate()) return;
    try { return await generateChat(id, { action, message, content }); }
    catch (error) { toast(error.message, { kind: 'error' }); }
  }

  function regenerate(message) {
    const newer = items.some(item => item.seq > message.seq);
    if (newer) confirmAction({ title: '重新生成回复？', label: '重新生成', danger: false,
      message: '此回复及后续消息会被替换。', action: async () => { void replaceMessage('regenerate', message); } });
    else void replaceMessage('regenerate', message);
  }

  async function toggleThinking() {
    if (thinkingPending) return;
    thinkingPending = true;
    try {
      const target = conversation ?? await newChat({ migrateDraft: true });
      if (!target) return;
      const effective = target.enable_thinking ?? matchingPreset()?.llama?.enable_thinking ?? false;
      saved(await updateConversation(target.id, { enable_thinking: !effective }));
    } catch (error) { toast(error.message, { kind: 'error' }); }
    finally { thinkingPending = false; }
  }

  async function openSettings() {
    const target = conversation ?? await newChat({ migrateDraft: true });
    if (!target || target.id !== id || disposed) return;
    settingsClose = openChatSettings(target, matchingPreset(), items, more, { saved, remove: removeChat });
  }

  async function stopSelected() {
    const target = activeChat()?.id === id ? id : remoteId();
    if (!target || target !== id) return;
    await stopChat(target);
    void statusBar.refresh();
    if (!activeChat()) void history();
  }

  function visibleMessages() {
    const value = activeChat()?.id === id ? activeChat() : localResult;
    if (!value?.meta) return items;
    const { meta, terminal, action, message } = value;
    const existing = items.find(item => item.id === meta.message_id && item.status !== 'streaming');
    if (existing) return items;
    const visible = items.filter(item => item.seq < meta.seq && (action !== 'edit' || item.seq < message.seq));
    if (action !== 'regenerate' && !visible.some(item => item.id === meta.user_message_id)) {
      visible.push({ id: meta.user_message_id, seq: meta.seq - 1, role: 'user', content: value.prompt, status: 'completed' });
    }
    visible.push(terminal?.message ?? { id: meta.message_id, seq: meta.seq, role: 'assistant', created_at: meta.started_at,
      content: value.content, reasoning_content: value.reasoning, status: terminal?.status ??
        (value.failure ? 'error' : value.stopping && value === localResult ? 'stopped' : 'streaming'),
      error_code: terminal?.error_code ?? value.failure?.code });
    return visible;
  }

  function renderMessages() {
    const visible = visibleMessages();
    const keys = new Set(visible.map(item => item.id));
    writing = true;
    for (const [key, row] of rows) {
      if (!keys.has(key)) { row.dispose(); row.root.remove(); rows.delete(key); }
    }
    const available = canGenerate();
    let reference = messages.firstElementChild;
    for (const item of visible) {
      let row = rows.get(item.id);
      if (!row) {
        row = chatMessage(item, { canGenerate, regenerate, edit: (target, content) => replaceMessage('edit', target, content) });
        rows.set(item.id, row);
      }
      if (row.root !== reference) messages.insertBefore(row.root, reference);
      reference = row.root.nextElementSibling;
      row.update(item, available, afterContent);
    }
    const key = JSON.stringify([visible.length > 0, id, loading, historyError, activeChat()?.id === id]);
    if (key !== renderEmptyKey) {
      renderEmptyKey = key;
      empty.hidden = Boolean(visible.length);
      empty.replaceChildren(historyError ? el('p', { class: 'critical' }, historyError) : icon('chat'),
        historyError ? button('重试', () => void history(), { glyph: 'refresh' }) :
          el('p', {}, loading ? '正在读取对话…' : activeChat()?.id === id ? '正在连接模型…' : '发送第一条消息，开始对话。'));
    }
    older.hidden = !more;
    writing = false;
    afterContent();
  }

  function syncComposer() {
    const status = getSlot('text').status;
    const waiting = queuedChat();
    const generating = activeChat()?.id === id || (id && remoteId() === id);
    const starting = canStartText(statusBar.selected());
    const ready = canGenerate();
    const queueable = provisioning.has(status?.state) || starting ||
      (running.has(status?.state) && !statusBar.ready());
    const label = starting ? '启动并发送' : queueable ? '就绪后发送' : '发送';
    if (send.dataset.label !== label) { send.dataset.label = label; send.replaceChildren(icon('send'), label); }
    send.hidden = Boolean(generating);
    send.disabled = !textarea.value.trim() || (id && !conversation) || preparing || Boolean(waiting) || (!ready && !queueable);
    stop.hidden = !generating;
    stop.disabled = Boolean(activeChat()?.stopping);
    banner.hidden = !waiting;
    if (waiting) {
      const other = waiting.id !== id;
      const preview = waiting.content.replace(/\s+/g, ' ').slice(0, 100);
      queuedLabel.textContent = (other ? '其他会话有消息排队 · ' : '就绪后发送 · ') + preview;
      queuedLink.hidden = !other;
      if (other) queuedLink.href = conversationHash(waiting.id);
    }
    const defaults = matchingPreset()?.llama;
    const effective = conversation?.enable_thinking ?? defaults?.enable_thinking;
    thinking.setAttribute('aria-pressed', String(effective === true));
    thinking.disabled = preparingHere || Boolean(id && !conversation);
    const sampling = { ...defaults?.default_sampling, ...conversation?.sampling };
    summary.textContent = [
      ['temperature', 'Temp'], ['top_p', 'Top-P'], ['repeat_penalty', '重复惩罚'], ['max_tokens', 'Max'],
    ].filter(([key]) => sampling[key] != null).map(([key, label]) => label + ' ' + sampling[key]).join(' · ') || '默认采样参数';
  }

  function render() {
    if (disposed) return;
    title.textContent = conversation?.title ?? '文本对话';
    statusBar.render(finalReply, queuedChat(), !preparingHere && (!id || Boolean(conversation)));
    syncComposer();
    renderMessages();
  }

  function syncRemote() {
    const remote = statusBar.remoteGeneration();
    const key = remote?.conversation_id === id ? remote?.message_id ?? id : null;
    if (key !== remoteKey && !activeChat() && id) {
      remoteKey = key;
      remotePollAt = performance.now();
      void history();
    }
  }

  const unsubscribe = subscribeChat((type, generation) => {
    if (type === 'meta') {
      announce('开始生成回复。');
      if (generation.id === id) {
        if (conversation) conversation = { ...conversation, title: generation.meta.title };
        if (generation.action === 'edit') {
          rows.get(generation.message?.id)?.closeEdit(false, generation.prompt);
          rows.get(generation.meta.user_message_id)?.closeEdit(false, generation.prompt);
        }
      }
    }
    if (type === 'failure') toast(generation.failure.message, { kind: 'error' });
    if (type === 'done') announce(generation.terminal.status === 'stopped' ? '生成已停止。' : '回复已完成。');
    if (type === 'error') announce('生成失败。', true);
    if (type === 'settled') {
      if (generation.id === id && generation.meta) {
        localResult = generation;
        if (Number.isFinite(generation.terminal?.message?.tokens_per_second)) finalReply = generation.terminal.message;
        void history();
      }
      void statusBar.refresh();
      void sidebar.refresh();
    }
    if (frame === null) frame = requestAnimationFrame(() => { frame = null; render(); });
  });

  return {
    root,
    mount() { void sidebar.refresh(); },
    select(requested) { select(requested ?? lastId ?? activeChat()?.id ?? null); },
    render() { render(); syncRemote(); },
    tick() {
      statusBar.tick();
      if (remoteKey && !activeChat() && !older.disabled && performance.now() - remotePollAt >= 3000) {
        remotePollAt = performance.now();
        void history();
      }
      for (const row of rows.values()) row.tick();
    },
    dispose() {
      disposed = true;
      unsubscribe();
      draftListeners.delete(draftChanged);
      queueListeners.delete(queueChanged);
      historyController?.abort();
      sidebar.dispose();
      statusBar.dispose();
      closeSidebar();
      settingsClose?.();
      narrow.removeEventListener('change', closeSidebar);
      if (frame !== null) cancelAnimationFrame(frame);
      for (const row of rows.values()) row.dispose();
    },
  };
}
