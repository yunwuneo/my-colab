import { ApiError, conversationPath, errorMessage, stopConversation, streamChat } from './api.js';

const listeners = new Set();
let active;

function publish(type, generation) {
  for (const listener of listeners) listener(type, generation);
}

export function subscribeChat(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function activeChat() { return active; }

export async function generateChat(id, { action = 'send', message, content, enableThinking } = {}) {
  if (active) throw new Error(errorMessage('generation_in_progress'));
  const controller = new AbortController();
  const generation = { id, action, message, prompt: content, content: '', reasoning: '', controller,
    started: Date.now() / 1000, meta: null, terminal: null, stopping: false };
  active = generation;
  publish('start', generation);
  const url = conversationPath(id) + '/messages' +
    (action === 'send' ? '' : '/' + encodeURIComponent(message.id) + '/' + action);
  const payload = {
    ...(action !== 'regenerate' ? { content } : {}),
    ...(enableThinking != null ? { enable_thinking: enableThinking } : {}),
  };

  try {
    await streamChat(url, payload, {
      signal: controller.signal,
      onEvent(event, data) {
        if (event === 'meta') generation.meta = data;
        else if (event === 'reasoning') generation.reasoning += data.text;
        else if (event === 'delta') generation.content += data.text;
        else if (event === 'done' || event === 'error') generation.terminal = data;
        else return;
        publish(event, generation);
      },
    });
  } catch (error) {
    if (!(error instanceof ApiError)) {
      // A transport failure can occur after the server has begun generating.
      await (generation.stopRequest ?? stopConversation(id)).catch(() => {});
    }
    if (!generation.stopping) {
      generation.failure = error;
      publish('failure', generation);
    }
  } finally {
    active = null;
    publish('settled', generation);
  }
  return generation;
}

export async function stopChat(id) {
  const generation = active?.id === id ? active : null;
  if (!generation) return stopConversation(id);
  if (generation.stopRequest) return generation.stopRequest;
  generation.stopping = true;
  publish('stopping', generation);
  generation.stopRequest = stopConversation(id).finally(() => {
    // Disconnect also triggers backend cleanup if the stop request cannot reach it.
    generation.controller.abort();
  });
  return generation.stopRequest;
}
