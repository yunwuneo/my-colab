const subscribers = new Set();
export const SLOT_NAMES = ['image', 'text'];

function freeze(value) {
  if (value && typeof value === 'object' && !Object.isFrozen(value)) {
    for (const child of Object.values(value)) freeze(child);
    Object.freeze(value);
  }
  return value;
}

let snapshot = freeze({
  status: null, statusReceivedAt: null, metrics: null, slots: {},
  connection: 'connecting', disconnectedAt: null, latest: [], presets: null, error: null,
});

export function current() { return snapshot; }
export function getSlot(slot = 'image') {
  return snapshot.slots[slot] ?? { status: null, metrics: null, statusReceivedAt: null };
}

export function subscribe(listener) {
  subscribers.add(listener);
  return () => subscribers.delete(listener);
}

export function update(patch, event = 'update') {
  const previous = snapshot;
  snapshot = freeze({ ...previous, ...patch });
  for (const listener of subscribers) listener(snapshot, event, previous);
}

function publish(status, slots, event) {
  const image = slots.image;
  update({ status, slots, statusReceivedAt: image.statusReceivedAt, metrics: image.metrics, error: status.error }, event);
}

export function setStatus(status) {
  const now = performance.now();
  const slots = {};
  for (const name of SLOT_NAMES) {
    const payload = status.slots?.[name] ?? (name === 'image' ? status : null);
    if (!payload) continue;
    const previous = getSlot(name);
    const server_ts = payload.server_ts ?? status.server_ts;
    const next = status.slots ? { ...payload, server_ts } : payload;
    if (server_ts < previous.status?.server_ts) {
      slots[name] = previous;
      continue;
    }
    let metrics = previous.status?.run_id === next.run_id ? previous.metrics : null;
    if (Object.hasOwn(next, 'metrics')) {
      const sample = next.metrics;
      const age = Number.isFinite(sample?.server_ts) && Number.isFinite(server_ts) ?
        Math.max(0, server_ts - sample.server_ts) : 0;
      if (!sample) metrics = null;
      else if (!metrics || sample.server_ts >= metrics.server_ts || !Number.isFinite(sample.server_ts)) {
        metrics = { ...sample, receivedAt: now - age * 1000 };
      }
    }
    slots[name] = { status: next, statusReceivedAt: now, metrics };
  }
  if (status.slots) {
    const { slot, driver, default_preset_id, server_ts, billing_warning, ...legacy } = slots.image.status;
    status = { ...status, ...legacy, slots: Object.fromEntries(
      Object.entries(slots).map(([name, entry]) => [name, entry.status])) };
  }
  publish(status, slots, 'status');
}

function patchSlot(name, data, event, reset = false, sample) {
  const previous = getSlot(name);
  const now = performance.now();
  const status = {
    ...(previous.status ?? { slot: name }),
    ...(reset ? { session: null, job: null, watchdog: null, metrics: null,
      model_downloads: [], downloads_supported: null, vm_disk: null } : {}),
    ...data,
  };
  const metrics = sample ? { ...sample, receivedAt: now } : reset ? null : previous.metrics;
  const statusReceivedAt = sample ? previous.statusReceivedAt : now;
  const slots = { ...snapshot.slots, [name]: { status, metrics, statusReceivedAt } };
  const aggregate = { ...snapshot.status };
  if (name === 'image') Object.assign(aggregate, data);
  else if (event === 'state_changed' && data.billing_warning !== undefined) aggregate.billing_warning = data.billing_warning;
  if (reset && name === 'image') {
    for (const key of ['session', 'job', 'watchdog', 'metrics', 'model_downloads', 'downloads_supported', 'vm_disk']) {
      aggregate[key] = status[key];
    }
  }
  if (aggregate.slots || name === 'text') {
    aggregate.slots = { ...aggregate.slots, [name]: status };
  }
  publish(aggregate, slots, event);
}

export function patchSlotStatus(slot, data) {
  patchSlot(slot, data, 'status', true);
}

export function receiveEvent(name, data) {
  if (name === 'snapshot') return setStatus(data);
  if (name === 'artifact_created' && data.artifact) {
    update({ latest: [data.artifact, ...snapshot.latest.filter(item => item.id !== data.artifact.id)].slice(0, 6) }, name);
    return;
  }
  if (!snapshot.status) return;
  if (name === 'metrics' && data.ccu) {
    if (!(data.ccu.server_ts < snapshot.status.ccu?.server_ts)) {
      update({ status: { ...snapshot.status, ccu: data.ccu } }, name);
    }
    return;
  }
  if (name === 'orphan_alert') {
    if (data.server_ts < snapshot.status.server_ts) return;
    const { slot, ...account } = data;
    const aggregate = { ...snapshot.status, ...account };
    const slots = { ...snapshot.slots };
    if (!aggregate.slots) slots.image = { ...slots.image, status: aggregate, statusReceivedAt: performance.now() };
    publish(aggregate, slots, name);
    return;
  }
  const slot = data.slot ?? 'image';
  if (!SLOT_NAMES.includes(slot)) return;
  const { status, metrics } = getSlot(slot);
  if (!status || (name !== 'metrics' && data.server_ts < status.server_ts)) return;
  const { slot: ignored, billing_warning, ...fields } = data;
  if (name === 'state_changed') {
    const reset = Object.hasOwn(data, 'run_id') && status.run_id !== data.run_id;
    if (billing_warning !== undefined) fields.billing_warning = billing_warning;
    patchSlot(slot, fields, name, reset);
    return;
  }
  if (data.run_id && data.run_id !== status.run_id) return;
  if (name === 'metrics' && !(data.server_ts < metrics?.server_ts)) {
    patchSlot(slot, { watchdog: data.watchdog, metrics: data }, name, false, data);
  } else if (name === 'download_progress') {
    patchSlot(slot, { job: data.job, server_ts: data.server_ts ?? status.server_ts }, name);
  } else if (name === 'model_downloads' && data.run_id === status.run_id) {
    patchSlot(slot, {
      model_downloads: data.items, downloads_supported: data.supported, vm_disk: data.vm_disk,
      server_ts: data.server_ts ?? status.server_ts,
    }, name);
  } else if (name === 'error' && data.error) {
    patchSlot(slot, { error: data.error, server_ts: data.server_ts ?? status.server_ts }, name);
  }
}

export function setConnection(connection) {
  if (snapshot.connection === connection) return;
  const disconnectedAt = connection === 'live' ? null : snapshot.disconnectedAt ?? performance.now();
  update({ connection, disconnectedAt }, 'connection');
}

function slotClock(slot) {
  return Math.max(snapshot.disconnectedAt, getSlot(slot).statusReceivedAt);
}

export function isStale(slot = 'image', at = performance.now()) {
  if (typeof slot === 'number') return isStale('image', slot);
  return snapshot.disconnectedAt !== null && at - slotClock(slot) > 10000;
}

export function telemetryTime(slot = 'image', at = performance.now()) {
  if (typeof slot === 'number') return telemetryTime('image', slot);
  return isStale(slot, at) ? slotClock(slot) + 10000 : at;
}

export function idleRemaining(slot = 'image') {
  const { status, metrics } = getSlot(slot);
  if (!Number.isFinite(metrics?.idle_remaining_seconds)) return null;
  if (status?.state === 'BUSY') return metrics.idle_remaining_seconds;
  return Math.max(0, metrics.idle_remaining_seconds - Math.max(0, telemetryTime(slot) - metrics.receivedAt) / 1000);
}

export function serverTime(slot = 'image', at = performance.now()) {
  if (typeof slot === 'number') return serverTime('image', slot);
  const entry = getSlot(slot);
  if (!Number.isFinite(entry.status?.server_ts)) return null;
  return entry.status.server_ts + Math.max(0, at - entry.statusReceivedAt) / 1000;
}
