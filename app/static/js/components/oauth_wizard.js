import { post } from '../api.js';
import { dialog } from '../utils/a11y.js';
import { button, clock, el, field, icon } from '../utils/format.js';
import { toast } from './toast.js';

export function openOAuthWizard(onFinish) {
  const panel = dialog('续期 Colab 授权');
  const steps = el('p', { class: 'muted' }, '1. 生成 Google 授权链接');
  const link = el('a', { class: 'btn btn-primary', target: '_blank', rel: 'noopener noreferrer', hidden: true },
    '在新标签页打开 Google', icon('external'));
  const expiration = el('p', { class: 'num dim', hidden: true });
  const code = el('textarea', { rows: 3, required: true, maxlength: 8192, autocomplete: 'off', spellcheck: 'false' });
  const submit = el('button', { type: 'submit', class: 'btn btn-primary' }, '验证并保存');
  const form = el('form', { class: 'stack', hidden: true },
    field('授权码或完整重定向 URL', code, '完成 Google 授权后，将授权结果粘贴到此处。'),
    el('div', { class: 'dialog-actions' }, submit));
  const message = el('p', { class: 'form-message', role: 'alert', hidden: true });
  let flowID;
  let end;
  let timer;

  function reset() {
    clearInterval(timer);
    flowID = undefined;
    end = undefined;
    code.value = '';
    form.hidden = true;
    link.hidden = true;
    link.removeAttribute('href');
    expiration.hidden = true;
    steps.textContent = '1. 生成 Google 授权链接';
  }

  function tick() {
    if (submit.disabled || !end) return;
    const remaining = (end - Date.now()) / 1000;
    if (remaining <= 0) {
      reset();
      message.textContent = '授权链接已过期，请重新生成。';
      message.hidden = false;
      generate.focus();
    } else expiration.textContent = '链接有效期 ' + clock(remaining);
  }

  const generate = button('生成授权链接', async () => {
    reset();
    message.hidden = true;
    generate.disabled = true;
    try {
      const result = await post('/colab-auth/start');
      if (!panel.root.open) return;
      const url = new URL(result.auth_url);
      if (url.origin !== 'https://accounts.google.com') throw new Error('授权链接不是预期的 Google 地址。');
      flowID = result.flow_id;
      end = Date.now() + result.expires_in * 1000;
      link.href = url.href;
      link.hidden = false;
      expiration.hidden = false;
      form.hidden = false;
      steps.textContent = '2. 在 Google 授权并粘贴返回结果';
      generate.textContent = '重新生成链接';
      timer = setInterval(tick, 1000);
      tick();
      link.focus();
    } catch (error) {
      message.textContent = error.message;
      message.hidden = false;
    } finally {
      generate.disabled = false;
    }
  }, { glyph: 'key' });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!flowID || !code.value.trim()) return;
    submit.disabled = true;
    generate.disabled = true;
    message.hidden = true;
    try {
      await post('/colab-auth/finish', { flow_id: flowID, code: code.value.trim() });
      reset();
      panel.close();
      toast('Colab 凭证已验证并保存。');
      await onFinish();
    } catch (error) {
      reset();
      message.textContent = error.message + ' 请生成新的授权链接后重试。';
      message.hidden = false;
    } finally {
      submit.disabled = false;
      generate.disabled = false;
    }
  });
  panel.root.addEventListener('close', reset, { once: true });
  panel.body.append(steps, el('div', { class: 'actions' }, generate, link), expiration, form, message);
  panel.open(generate);
}
