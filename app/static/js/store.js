const subscribers = new Set();

function freeze(value) {
  if (value && typeof value === 'object' && !Object.isFrozen(value)) {
    for (const child of Object.values(value)) freeze(child);
    Object.freeze(value);
  }
  return value;
}

let snapshot = freeze({
  status: null, statusReceivedAt: null, metrics: null, connection: 'connecting', disconnectedAt: null,
  latest: [], presets: null, error: null,
});

export function current() { return snapshot; }

export function subscribe(listener) {
  subscribers.add(listener);
  return () => subscribers.delete(listener);
}

export function update(patch, event = 'update') {
  const previous = snapshot;
  snapshot = freeze({ ...previous, ...patch });
  for (const listener of subscribers) listener(snapshot, event, previous);
}

export function setStatus(status) {
  const sameRun = snapshot.status?.run_id === status.run_id;
  const now = performance.now();
  let metrics = sameRun ? snapshot.metrics : null;
  if (Object.hasOwn(status, 'metrics')) {
    const sample = status.metrics;
    const age = Number.isFinite(sample?.server_ts) ? Math.max(0, status.server_ts - sample.server_ts) : 0;
    if (!sample) metrics = null;
    else if (!metrics || sample.server_ts >= metrics.server_ts || !Number.isFinite(sample.server_ts)) {
      metrics = { ...sample, receivedAt: now - age * 1000 };
    }
  }
  update({ status, statusReceivedAt: now, metrics, error: status.error }, 'status');
}

export function receiveEvent(name, data) {
  const status = snapshot.status;
  if (name === 'snapshot') {
    setStatus(data);
    return;
  }
  if (name === 'artifact_created' && data.artifact) {
    update({ latest: [data.artifact, ...snapshot.latest.filter(item => item.id !== data.artifact.id)].slice(0, 6) }, name);
    return;
  }
  if (!status) return;
  if (name !== 'metrics' && data.server_ts < status.server_ts) return;
  if (name === 'state_changed') {
    const sameRun = !Object.hasOwn(data, 'run_id') || status.run_id === data.run_id;
    const base = sameRun ? status : { ...status, session: null, job: null, watchdog: null, metrics: null };
    update({
      status: { ...base, ...data },
      statusReceivedAt: performance.now(),
      metrics: sameRun ? snapshot.metrics : null,
      error: Object.hasOwn(data, 'error') ? data.error : snapshot.error,
    }, name);
    return;
  }
  if (data.run_id && data.run_id !== status.run_id) return;
  if (name === 'metrics') {
    if (data.ccu) update({ status: { ...status, ccu: data.ccu } }, name);
    else if (!(data.server_ts < snapshot.metrics?.server_ts)) {
      update({ status: { ...status, watchdog: data.watchdog }, metrics: { ...data, receivedAt: performance.now() } }, name);
    }
  } else if (name === 'download_progress') {
    update({ status: { ...status, job: data.job, server_ts: data.server_ts }, statusReceivedAt: performance.now() }, name);
  } else if (name === 'orphan_alert') {
    update({ status: { ...status, ...data }, statusReceivedAt: performance.now() }, name);
  } else if (name === 'error' && data.error) {
    update({ status: { ...status, error: data.error, server_ts: data.server_ts },
      statusReceivedAt: performance.now(), error: data.error }, name);
  }
}

export function setConnection(connection) {
  if (snapshot.connection === connection) return;
  const disconnectedAt = connection === 'live' ? null : snapshot.disconnectedAt ?? performance.now();
  update({ connection, disconnectedAt }, 'connection');
}

export function isStale(at = performance.now()) {
  return snapshot.disconnectedAt !== null && at - Math.max(snapshot.disconnectedAt, snapshot.statusReceivedAt) > 10000;
}

export function telemetryTime(at = performance.now()) {
  return isStale(at) ? Math.max(snapshot.disconnectedAt, snapshot.statusReceivedAt) + 10000 : at;
}

export function idleRemaining() {
  const { status, metrics } = snapshot;
  if (!Number.isFinite(metrics?.idle_remaining_seconds)) return null;
  if (status?.state === 'BUSY') return metrics.idle_remaining_seconds;
  return Math.max(0, metrics.idle_remaining_seconds - Math.max(0, telemetryTime() - metrics.receivedAt) / 1000);
}

export function serverTime(at = performance.now()) {
  if (!Number.isFinite(snapshot.status?.server_ts)) return null;
  return snapshot.status.server_ts + Math.max(0, at - snapshot.statusReceivedAt) / 1000;
}
