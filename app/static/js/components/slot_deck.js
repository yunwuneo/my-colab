import { getSlot, SLOT_NAMES } from '../store.js';
import { button, el, icon, statusPill } from '../utils/format.js';
import { SLOT_LABEL, slotActions, slotLink } from './telemetry_bar.js';

export function slotDeck(refreshStatus) {
  const root = el('section', { class: 'slot-deck', 'aria-label': '运行时槽位' });
  const cards = new Map();
  const panel = el('section', { id: 'slot-stage', class: 'slot-stage' });

  for (const name of SLOT_NAMES) {
    const id = 'slot-tab-' + name;
    const badge = el('span');
    const tab = button(SLOT_LABEL[name], () => { location.hash = slotLink(name); }, { kind: 'slot-tab btn-quiet' });
    tab.id = id;
    tab.setAttribute('aria-controls', panel.id);
    tab.replaceChildren(el('span', { class: 'slot-tab-label' }, icon(name === 'image' ? 'image' : 'chat'),
      SLOT_LABEL[name] + ' · ' + (name === 'image' ? 'ComfyUI' : 'llama.cpp')), badge);
    const actions = el('div', { class: 'actions' });
    const card = el('div', { class: 'card slot-card', 'data-slot': name }, tab, actions);
    root.append(card);
    cards.set(name, { tab, badge, card, actions });
  }

  return {
    root, panel,
    render(selected) {
      panel.dataset.slot = selected;
      panel.setAttribute('aria-labelledby', 'slot-tab-' + selected);
      for (const [name, item] of cards) {
        const { status } = getSlot(name);
        item.card.dataset.selected = String(name === selected);
        item.tab.setAttribute('aria-pressed', String(name === selected));
        const key = [status?.state, status?.run_id, status?.tunnel_state, status?.session?.gpu].join(':');
        if (item.key === key) continue;
        item.key = key;
        item.badge.replaceChildren(statusPill(status?.state));
        if (status?.session?.gpu) item.badge.append(el('small', { class: 'num dim' }, ' ' + status.session.gpu));
        item.actions.replaceChildren(...slotActions(name, status, refreshStatus));
        item.actions.hidden = !item.actions.childElementCount;
      }
    },
  };
}
