import { errorMessage } from '../api.js';
import { button, el, icon, numberText } from '../utils/format.js';
import { incrementalMarkdown } from '../utils/markdown.js';
import { toast } from './toast.js';

export async function copyChatText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('已复制。');
  } catch { toast('无法访问剪贴板。', { kind: 'error' }); }
}

export function chatMessage(message, actions) {
  const user = message.role === 'user';
  const root = el('article', { class: 'chat-message', 'data-role': message.role });
  const head = el('span', { class: 'chat-role' }, user ? '你' : '助手');
  const body = el('div', { class: 'chat-message-body' });
  const content = el('div', { class: user ? 'chat-user-text' : 'chat-reply-text' });
  const markdown = user ? null : incrementalMarkdown(content);
  const reason = el('div');
  const reasonMarkdown = user ? null : incrementalMarkdown(reason);
  const timer = el('span', { class: 'num dim' });
  const think = el('details', { class: 'think-block', hidden: true },
    el('summary', {}, icon('thought'), el('span', {}, '思考过程'), timer), reason);
  const stats = el('div', { class: 'chat-message-stats dim num' });
  const copy = button('复制消息', () => copyChatText(current.content), { kind: 'btn-small btn-quiet', glyph: 'copy', iconOnly: true });
  const change = button(user ? '编辑并重发' : '重新生成', () => user ? beginEdit() : actions.regenerate(current),
    { kind: 'btn-small btn-quiet', glyph: user ? 'edit' : 'refresh', iconOnly: true });
  const tools = el('div', { class: 'actions chat-message-actions' }, copy, change, stats);
  if (!user) body.append(think);
  body.append(content, tools);
  root.append(head, body);
  let current = message;
  let manual = false;
  let wasThinking = false;
  let thinkingStart;
  let thinkingEnd;
  let lastContent;
  let lastReasoning;
  let lastStreaming;
  let lastThinking;
  let editor;

  think.firstElementChild.addEventListener('click', () => { manual = true; });

  function closeEdit(restoreFocus = false, nextContent) {
    if (!editor) return;
    if (nextContent !== undefined && user) {
      current = { ...current, content: nextContent };
      lastContent = nextContent;
      content.textContent = nextContent;
    }
    editor.remove();
    editor = null;
    content.hidden = false;
    if (restoreFocus) change.focus();
  }

  function beginEdit() {
    if (editor || !actions.canGenerate()) return;
    const edit = el('textarea', { 'aria-label': '编辑消息', rows: 4, maxlength: 200000 }, current.content);
    const form = el('form', { class: 'stack chat-edit' }, edit,
      el('p', { class: 'muted' }, '保存后会替换这条消息及其后续回复。'));
    const submit = el('button', { class: 'btn btn-text', type: 'submit' }, '编辑并重发');
    form.append(el('div', { class: 'actions' }, button('取消', () => closeEdit(true)), submit));
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (!edit.value.trim() || !actions.canGenerate()) return;
      submit.disabled = true;
      try {
        const generation = await actions.edit(current, edit.value);
        if (generation?.meta && editor) closeEdit(false, generation.prompt);
      } finally { submit.disabled = false; }
    });
    content.hidden = true;
    editor = form;
    body.insertBefore(form, tools);
    edit.focus();
  }

  function tick() {
    if (think.hidden) return;
    if (wasThinking && thinkingStart != null) {
      timer.textContent = Math.max(0, Math.floor((performance.now() - thinkingStart) / 1000)) + 's';
    } else {
      timer.textContent = thinkingEnd != null ? thinkingEnd + 's' : '';
    }
  }

  function update(next, canGenerate, after) {
    current = next;
    const streaming = next.status === 'streaming';
    const thinking = streaming && Boolean(next.reasoning_content) && !next.content;
    if (!manual && (thinking || wasThinking)) think.open = thinking;
    if (thinking && !wasThinking) {
      thinkingStart = performance.now();
      thinkingEnd = undefined;
    }
    if (wasThinking && !thinking && thinkingStart != null) {
      thinkingEnd = Math.max(0, Math.round((performance.now() - thinkingStart) / 1000));
    }
    wasThinking = thinking;
    think.hidden = !next.reasoning_content;
    if (next.reasoning_content !== lastReasoning || streaming !== lastStreaming || thinking !== lastThinking) {
      lastReasoning = next.reasoning_content;
      reasonMarkdown?.update(next.reasoning_content ?? '', thinking, after);
    }
    if (next.content !== lastContent || streaming !== lastStreaming || thinking !== lastThinking) {
      lastContent = next.content;
      if (user) content.textContent = next.content;
      else markdown.update(next.content ?? '', streaming && !thinking, after);
    }
    lastStreaming = streaming;
    lastThinking = thinking;
    change.disabled = !canGenerate || streaming;
    copy.disabled = !next.content;
    const stopped = next.status === 'stopped';
    const failed = next.status === 'error';
    const metrics = [
      Number.isFinite(next.completion_tokens) ? next.completion_tokens + ' tokens' : null,
      Number.isFinite(next.tokens_per_second) ? numberText(next.tokens_per_second, 1) + ' tok/s' : null,
      Number.isFinite(next.completed_at) && Number.isFinite(next.created_at) ?
        numberText(Math.max(0, next.completed_at - next.created_at), 1) + 's' : null,
    ].filter(Boolean);
    const statText = metrics.join(' · ');
    const key = JSON.stringify([statText, stopped, failed, next.error_code]);
    if (stats.dataset.key !== key) {
      stats.dataset.key = key;
      stats.replaceChildren(statText);
      if (stopped) stats.append(el('span', { class: 'pill' }, '已停止'));
      if (failed) stats.append(el('span', { class: 'pill critical' }, errorMessage(next.error_code ?? 'generation_failed')));
    }
    tick();
  }

  return { root, update, tick, closeEdit, dispose() { markdown?.dispose(); reasonMarkdown?.dispose(); } };
}
