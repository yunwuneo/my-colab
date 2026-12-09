import { exportConversationUrl, updateConversation } from '../api.js';
import { dialog } from '../utils/a11y.js';
import { button, detailList, el, field, icon, selectControl } from '../utils/format.js';
import { toast } from './toast.js';

const FIELDS = [
  ['temperature', 'Temperature', 0, 2, 0.01, 0.8],
  ['top_p', 'Top-P', 0.01, 1, 0.01, 0.95],
  ['repeat_penalty', 'Repeat Penalty', 0.5, 2, 0.01, 1.1],
  ['max_tokens', 'Max Tokens', 1, 131072, 1, 2048],
];

function sliderPair([key, name, min, max, step, fallback], value, presetValue, id) {
  const initial = presetValue ?? fallback;
  const range = el('input', { type: 'range', 'aria-label': name + '滑块', min, max, step, value: value ?? initial });
  const number = el('input', { type: 'number', class: 'num', min: key === 'top_p' ? 0 : min, max,
    step: key === 'max_tokens' ? 1 : 'any', id, value, placeholder: initial });
  function sync() {
    range.value = number.value || initial;
    number.setCustomValidity(key === 'top_p' && number.value && Number(number.value) <= 0 ? 'Top-P 必须大于 0。' : '');
  }
  range.addEventListener('input', () => { number.value = range.value; sync(); });
  number.addEventListener('input', sync);
  sync();
  return { key, number, sync, root: el('div', { class: 'slider-pair' }, el('label', { for: id }, name), range, number) };
}

export function openChatSettings(conversation, preset, messages, hasMore, { saved, remove }) {
  const panel = dialog('对话参数', 'drawer chat-settings');
  const llama = preset?.llama;
  const prompt = el('textarea', { rows: 5, maxlength: 32768 }, conversation.system_prompt);
  const thinking = selectControl([['', '继承预设'], ['1', '启用'], ['0', '关闭']], '思考模式',
    conversation.enable_thinking == null ? '' : String(Number(conversation.enable_thinking)));
  const fields = FIELDS.map((entry, index) => sliderPair(entry, conversation.sampling?.[entry[0]],
    llama?.default_sampling?.[entry[0]], panel.titleNode.id + '-setting-' + index));
  let restored = false;
  const reset = button('恢复预设默认', () => {
    restored = true;
    prompt.value = llama?.system_prompt ?? '';
    thinking.value = '';
    for (const input of fields) { input.number.value = ''; input.sync(); }
  }, { glyph: 'refresh', kind: 'btn-small' });
  const submit = el('button', { type: 'submit', class: 'btn btn-text' }, '保存参数');
  const error = el('p', { class: 'form-message', hidden: true, role: 'alert' });
  const form = el('form', { class: 'stack' }, field('System Prompt', prompt), field('思考模式', thinking),
    el('fieldset', { class: 'editor-group stack' }, el('legend', {}, '采样参数'), fields.map(entry => entry.root)),
    error, el('div', { class: 'actions' }, reset, submit));
  form.addEventListener('submit', async event => {
    event.preventDefault();
    submit.disabled = true;
    error.hidden = true;
    const sampling = restored ? {} : { ...conversation.sampling };
    for (const { key, number } of fields) {
      if (number.value) sampling[key] = Number(number.value);
      else delete sampling[key];
    }
    try {
      const updated = await updateConversation(conversation.id, { system_prompt: prompt.value,
        enable_thinking: thinking.value === '' ? null : thinking.value === '1', sampling });
      saved(updated);
      toast('对话参数已保存。');
      panel.close();
    } catch (failure) {
      error.textContent = failure.message;
      error.hidden = false;
    } finally { submit.disabled = false; }
  });

  const include = el('input', { type: 'checkbox' });
  const md = el('a', { class: 'btn btn-small' }, icon('file-text'), 'Markdown');
  const json = el('a', { class: 'btn btn-small' }, icon('braces'), 'JSON');
  function exportLinks() {
    md.href = exportConversationUrl(conversation.id, 'md', include.checked);
    json.href = exportConversationUrl(conversation.id, 'json', include.checked);
  }
  include.addEventListener('change', exportLinks);
  exportLinks();
  const tokens = messages.reduce((sum, message) => sum + (message.completion_tokens ?? 0), 0);
  panel.body.append(form,
    el('section', { class: 'stack chat-settings-section' }, el('h3', {}, '会话统计'),
      detailList([['消息', (hasMore ? '已加载 ' : '') + messages.length],
        ['回复 tokens', (hasMore ? '已加载 ' : '') + tokens]])),
    el('section', { class: 'stack chat-settings-section' }, el('h3', {}, '导出对话'),
      el('label', { class: 'check-row' }, include, '包含思考过程'), el('div', { class: 'actions' }, md, json)),
    el('div', { class: 'actions' }, button('删除对话', () => remove(conversation, panel.close), { kind: 'btn-stop', glyph: 'trash' })));
  panel.open(prompt);
  return panel.close;
}
