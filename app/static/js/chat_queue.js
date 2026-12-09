import { chatStatus } from './api.js';
import { activeChat, generateChat } from './chat_stream.js';
import { getSlot, subscribe } from './store.js';
import { provisioning, running } from './utils/format.js';

let entry;
let timer;
let unsubscribe;
let checking = false;
let nextProbe = 0;

export function queuedChat() { return entry; }

function clear() {
  clearInterval(timer);
  unsubscribe?.();
  unsubscribe = null;
  const item = entry;
  entry = null;
  item?.changed();
  return item;
}

export function cancelQueuedChat(message) {
  const item = clear();
  if (item) item.restore(message);
}

export function queueChat(item) {
  if (entry) throw new Error('已有消息等待发送。');
  entry = item;
  nextProbe = 0;
  unsubscribe = subscribe(() => { void check(); });
  timer = setInterval(check, 1500);
  item.changed();
  void check();
}

async function check() {
  const item = entry;
  if (!item || checking || item.starting) return;
  const status = getSlot('text').status;
  if (!status) return;
  if (provisioning.has(status.state)) {
    if (!item.runId) item.runId = status.run_id;
    else if (item.runId !== status.run_id) cancelQueuedChat('本次启动已结束，待发消息已退回输入框。');
    return;
  }
  if (['IDLE', 'ERROR', 'STOPPING'].includes(status.state) || (item.runId && status.run_id !== item.runId)) {
    cancelQueuedChat('本次启动已结束，待发消息已退回输入框。');
    return;
  }
  if (!running.has(status.state) || activeChat() || performance.now() < nextProbe) return;
  checking = true;
  nextProbe = performance.now() + 1200;
  try {
    const availability = await chatStatus();
    const latest = getSlot('text').status;
    if (entry !== item || !availability.service_ready || availability.active_generation || activeChat() ||
        !running.has(latest?.state) || latest.run_id !== status.run_id) return;
    clear();
    const finished = await generateChat(item.id, { content: item.content, enableThinking: item.thinking });
    if (!finished.meta) item.restore(finished.failure?.message, { notified: Boolean(finished.failure) });
  } catch (error) {
    if (entry !== item && entry) return;
    if (entry === item) {
      if (error.status === 401) cancelQueuedChat(error.message);
    } else item.restore(error.message);
  } finally { checking = false; }
}
