import { announce } from '../utils/a11y.js';
import { button, el } from '../utils/format.js';

const stacks = new WeakMap();

export function toast(message, { kind = 'info', action, label, timeout = 6500, container = document.body } = {}) {
  let stack = stacks.get(container);
  if (!stack) {
    stack = el('div', { class: 'toast-stack', 'aria-label': '通知',
      'aria-live': container === document.body ? null : 'polite' });
    container.append(stack);
    stacks.set(container, stack);
  }
  const card = el('div', { class: 'card toast', 'data-kind': kind }, el('p', {}, message));
  let timer;
  function dismiss() { clearTimeout(timer); card.remove(); }
  function schedule() { if (timeout) timer = setTimeout(dismiss, timeout); }
  card.append(button('关闭通知', dismiss, { kind: 'btn-quiet', glyph: 'close', iconOnly: true }));
  if (action) card.append(button(label, async event => {
    const control = event.currentTarget;
    control.disabled = true;
    try { await action(); dismiss(); }
    catch (error) { toast(error.message, { kind: 'error' }); }
    finally { control.disabled = false; }
  }, { kind: 'btn-small' }));
  card.addEventListener('pointerenter', () => clearTimeout(timer));
  card.addEventListener('pointerleave', schedule);
  card.addEventListener('focusin', () => clearTimeout(timer));
  card.addEventListener('focusout', event => { if (!card.contains(event.relatedTarget)) schedule(); });
  stack.append(card);
  if (stack.childElementCount > 5) stack.firstElementChild.remove();
  if (container === document.body) announce(message, kind === 'error');
  schedule();
  return dismiss;
}

export async function withButton(event, action) {
  const control = event.currentTarget;
  control.disabled = true;
  try { return await action(); }
  catch (error) { toast(error.message, { kind: 'error' }); }
  finally { control.disabled = false; }
}
