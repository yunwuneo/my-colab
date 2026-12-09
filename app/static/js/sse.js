import { api } from './api.js';

const DELAYS = [1000, 2000, 4000, 8000, 15000];
const EVENTS = ['snapshot', 'state_changed', 'log_chunk', 'download_progress', 'model_downloads', 'metrics', 'artifact_created', 'orphan_alert', 'error', 'ping'];

export function connectEvents({ event, connection, poll }) {
  let source;
  let reconnectTimer;
  let pollTimer;
  let watchdog;
  let attempts = 0;
  let stopped = false;
  let live = false;
  let polling = false;
  let controller;

  function armWatchdog(wait = 35000) {
    clearTimeout(watchdog);
    watchdog = setTimeout(disconnect, wait);
  }

  async function pollStatus() {
    if (polling || live || stopped) return;
    polling = true;
    controller = new AbortController();
    try {
      const status = await api('/status', { signal: controller.signal });
      if (!stopped && !live) {
        connection('polling');
        event('snapshot', status);
        poll?.();
      }
    } catch (error) {
      if (error.name !== 'AbortError' && !stopped && !live) connection('offline');
    } finally {
      polling = false;
    }
  }

  function disconnect() {
    clearTimeout(watchdog);
    source?.close();
    source = null;
    live = false;
    connection('offline');
    if (stopped || reconnectTimer) return;
    const delay = DELAYS[Math.min(attempts++, DELAYS.length - 1)];
    void pollStatus();
    if (attempts >= 3 && !pollTimer) pollTimer = setInterval(pollStatus, 5000);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      open();
    }, delay);
  }

  function open() {
    if (stopped) return;
    if (typeof EventSource !== 'function') {
      disconnect();
      return;
    }
    const stream = new EventSource('/_colab/api/events');
    source = stream;
    armWatchdog(12000);
    for (const type of EVENTS) {
      stream.addEventListener(type, message => {
        if (stopped || stream !== source) return;
        if (type === 'error' && !('data' in message)) {
          disconnect();
          return;
        }
        let data;
        try { data = JSON.parse(message.data); } catch { return; }
        if (type === 'snapshot') {
          live = true;
          attempts = 0;
          controller?.abort();
          clearInterval(pollTimer);
          pollTimer = null;
        }
        armWatchdog();
        if (type !== 'ping') event(type, data);
        if (type === 'snapshot') connection('live');
      });
    }
  }

  open();
  return () => {
    stopped = true;
    source?.close();
    controller?.abort();
    clearTimeout(reconnectTimer);
    clearTimeout(watchdog);
    clearInterval(pollTimer);
  };
}
