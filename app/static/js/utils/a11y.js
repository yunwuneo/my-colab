import { button, el } from './format.js';

const escapeStack = [];
let sequence = 0;
const FOCUSABLE = 'button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href], video[controls], audio[controls], details > summary:first-of-type, [tabindex]:not([tabindex="-1"])';

function focusable(root) {
  return [...root.querySelectorAll(FOCUSABLE)].filter(node => node.getClientRects().length);
}

document.addEventListener('keydown', event => {
  const layer = escapeStack.at(-1);
  if (!layer) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    layer.close();
  } else if (event.key === 'Tab') {
    const nodes = focusable(layer.root);
    const first = nodes[0];
    const last = nodes.at(-1);
    if (!first) {
      event.preventDefault();
      return;
    }
    if (!layer.root.contains(document.activeElement) || document.activeElement === (event.shiftKey ? first : last)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    }
  }
});

export function trackLayer(root, close, initial, restore = document.activeElement) {
  const layer = { root, close };
  escapeStack.push(layer);
  (initial ?? focusable(root)[0] ?? root).focus();
  return () => {
    const index = escapeStack.indexOf(layer);
    if (index === -1) return;
    escapeStack.splice(index, 1);
    if (restore?.isConnected && !restore.disabled) restore.focus();
    if (!restore || document.activeElement !== restore) document.getElementById('main-content')?.focus();
  };
}

export function dialog(title, type = '') {
  const id = 'dialog-title-' + ++sequence;
  const opener = document.activeElement;
  const root = el('dialog', { class: type, 'aria-labelledby': id, tabindex: '-1' });
  const close = () => { if (root.open) root.close(); };
  const titleNode = el('h2', { id }, title);
  const body = el('div', { class: 'dialog-body' },
    el('header', { class: 'dialog-head' }, titleNode, button('关闭', close, { glyph: 'close', iconOnly: true })));
  root.append(body);
  let release;
  root.addEventListener('cancel', event => { event.preventDefault(); close(); });
  root.addEventListener('close', () => { release?.(); root.remove(); }, { once: true });

  return {
    root, body, titleNode, close,
    open(initial) {
      document.body.append(root);
      root.showModal();
      release = trackLayer(root, close, initial, opener);
    },
  };
}

export function confirmAction({ title, message, label, cancelLabel = '取消', extra, action, danger = true }) {
  const panel = dialog(title);
  const cancel = button(cancelLabel, panel.close);
  const error = el('p', { role: 'alert', class: 'form-message', hidden: true });
  const confirm = button(label, async () => {
    confirm.disabled = true;
    error.hidden = true;
    try {
      await action();
      panel.close();
    } catch (failure) {
      error.textContent = failure.message;
      error.hidden = false;
    } finally {
      confirm.disabled = false;
    }
  }, { kind: danger ? 'btn-danger' : 'btn-primary' });
  panel.body.append(el('div', { class: 'dialog-message muted' }, message), ...(extra ? [extra] : []),
    error, el('div', { class: 'dialog-actions' }, cancel, confirm));
  panel.open(cancel);
  return panel.close;
}

let announcer;
export function announce(message, urgent = false) {
  if (!announcer) {
    announcer = {
      polite: el('div', { class: 'sr-only', role: 'status', 'aria-atomic': 'true' }),
      urgent: el('div', { class: 'sr-only', role: 'alert', 'aria-atomic': 'true' }),
    };
    document.body.append(announcer.polite, announcer.urgent);
  }
  const node = urgent ? announcer.urgent : announcer.polite;
  node.textContent = message;
}
