const SVG_NS = 'http://www.w3.org/2000/svg';
const NONE = '—';
const lifecycle = {
  IDLE: ['空闲', '○'],
  ALLOCATING: ['分配 GPU', '◇'],
  BOOTSTRAPPING: ['初始化', '◈'],
  DOWNLOADING: ['下载模型', '↓'],
  STARTING: ['启动服务', '▷'],
  READY: ['就绪', '✓'],
  BUSY: ['运行任务', '◆'],
  STOPPING: ['停止中', '■'],
  ERROR: ['故障', '✕'],
  ORPHAN: ['孤儿实例', '!'],
};
export const provisioning = new Set(['ALLOCATING', 'BOOTSTRAPPING', 'DOWNLOADING', 'STARTING']);
export const running = new Set(['READY', 'BUSY']);
export function uncleanedEndpoints(status) {
  const raw = status?.uncleaned_endpoints;
  const list = Array.isArray(raw) ? raw : raw && typeof raw === 'object' ? Object.values(raw) : [];
  const values = [...new Set(list.filter(item => typeof item === 'string' && item))];
  if (values.length) return values;
  return status?.uncleaned_endpoint ? [status.uncleaned_endpoint] : [];
}
export function hasBillingWarning(status) {
  return Boolean(status?.billing_warning || uncleanedEndpoints(status).length || status?.orphans?.length);
}
export const authLabel = {
  OK: '已授权', MISSING: '缺少凭证', EXPIRED: '授权已过期', UNKNOWN: '待验证',
};
export const tunnelLabel = {
  CONNECTED: '已连接', CONNECTING: '连接中', RECONNECTING: '重新连接中', DISCONNECTED: '未连接',
};

export function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (value === null || value === undefined || value === false) continue;
    const lower = key.toLowerCase();
    if (lower === 'class') node.className = value;
    else if (lower.startsWith('on') || lower === 'style') throw new Error('Use DOM listeners and external styles');
    else node.setAttribute(key, value === true ? '' : String(value));
  }
  for (const child of children.flat()) {
    if (child !== null && child !== undefined && child !== false) node.append(child instanceof Node ? child : String(child));
  }
  return node;
}

export function icon(name) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', '/_colab/assets/icons.svg#' + name);
  svg.append(use);
  return svg;
}

export function button(label, action, { kind = '', glyph, iconOnly = false, disabled = false } = {}) {
  const node = el('button', {
    type: 'button',
    class: ['btn', kind, iconOnly ? 'btn-icon' : ''].filter(Boolean).join(' '),
    'aria-label': iconOnly ? label : null, title: iconOnly ? label : null,
    disabled,
  }, glyph && icon(glyph), iconOnly ? null : label);
  if (action) node.addEventListener('click', action);
  return node;
}

export function numberText(value, digits = 0) {
  return Number.isFinite(value) ? value.toFixed(digits) : NONE;
}

export function cu(value) {
  return numberText(value, 2);
}

export function clock(seconds) {
  if (!Number.isFinite(seconds)) return NONE;
  const rounded = Math.ceil(Math.max(0, seconds));
  const minutes = Math.floor(rounded / 60);
  return String(minutes).padStart(2, '0') + ':' + String(rounded % 60).padStart(2, '0');
}

export function duration(seconds) {
  if (!Number.isFinite(seconds)) return NONE;
  const minutes = Math.floor(Math.max(0, seconds) / 60);
  return minutes >= 60 ? Math.floor(minutes / 60) + ' h ' + minutes % 60 + ' m' : clock(seconds);
}

export function gib(bytes) {
  return Number.isFinite(bytes) ? numberText(bytes / 1024 ** 3, 2) + ' GiB' : NONE;
}

export function byteSize(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return NONE;
  const units = ['B', 'KiB', 'MiB', 'GiB'];
  let index = 0;
  while (bytes >= 1024 && index < units.length - 1) {
    bytes /= 1024;
    index++;
  }
  return numberText(bytes, index ? 1 : 0) + ' ' + units[index];
}

export function mibToGib(mib) {
  return Number.isFinite(mib) ? numberText(mib / 1024, 1) + ' GiB' : NONE;
}

export function speed(bps) {
  return Number.isFinite(bps) ? numberText(bps / 1000 ** 2, 2) + ' MB/s' : NONE;
}

const timeFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' });
const relativeFormat = new Intl.RelativeTimeFormat('zh-CN', { numeric: 'auto' });

export function timestamp(seconds) {
  return Number.isFinite(seconds) ? timeFormat.format(seconds * 1000) : NONE;
}

export function relative(seconds) {
  if (!Number.isFinite(seconds)) return NONE;
  const difference = seconds - Date.now() / 1000;
  if (Math.abs(difference) < 60) return relativeFormat.format(Math.round(difference), 'second');
  if (Math.abs(difference) < 3600) return relativeFormat.format(Math.round(difference / 60), 'minute');
  if (Math.abs(difference) < 86400) return relativeFormat.format(Math.round(difference / 3600), 'hour');
  return relativeFormat.format(Math.round(difference / 86400), 'day');
}

export function resolution({ width, height }) {
  return width && height ? String(width) + ' × ' + String(height) : NONE;
}

export function statusLabel(state) {
  return lifecycle[state]?.[0] ?? '正在连接';
}

export function statusPill(state) {
  return el('span', { class: 'pill status-pill', 'data-state': state },
    el('span', { class: 'status-symbol', 'aria-hidden': 'true' }, lifecycle[state]?.[1] ?? '…'), statusLabel(state));
}

export function heading(title, description, action, level = 'h1') {
  return el('div', { class: 'view-heading' }, el('div', {},
    el(level, {}, title), description && el('p', { class: 'muted' }, description)), action);
}

export function field(label, control, help) {
  return el('label', { class: 'field' }, label, control, help && el('small', {}, help));
}

export function selectControl(options, label, selected) {
  const select = el('select', { 'aria-label': label });
  for (const [value, text] of options) select.append(el('option', { value }, text));
  if (selected !== undefined) select.value = selected;
  return select;
}

export function detailList(rows) {
  return el('dl', { class: 'detail-list' }, rows.map(([label, value]) =>
    el('div', {}, el('dt', { class: 'muted' }, label), el('dd', {}, value))));
}

export function artifactFile(artifact) {
  return '/_colab/api/outputs/' + encodeURIComponent(artifact.id) + '/file';
}

export function artifactThumb(artifact) {
  const frame = el('span', { class: 'artifact-media' });
  if (artifact.kind === 'image') {
    const image = el('img', { src: artifactFile(artifact), alt: '', loading: 'lazy', decoding: 'async' });
    image.addEventListener('error', () => frame.replaceChildren(icon('image')), { once: true });
    frame.append(image);
  } else frame.append(icon(artifact.kind === 'video' ? 'film' : 'audio'));
  return frame;
}
