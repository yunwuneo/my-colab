import { cancelModelDownload, enqueueModelDownload, errorMessage, getSessionDownloads, post } from '../api.js';
import { receiveEvent } from '../store.js';
import { dialog } from '../utils/a11y.js';
import { button, byteSize, el, field, icon } from '../utils/format.js';
import { DIRECTORY_GROUPS, SUBDIRS, parseDownloadUrl, splitTargetPrefix, validTargetPath } from '../utils/url_parser.js';
import { toast } from './toast.js';

const labels = {
  queued: '排队中', downloading: '下载中', verifying: '校验中',
  cancelling: '正在取消', cancelled: '已取消', error: '失败', done: '已落盘',
};
const active = new Set(['downloading', 'verifying', 'cancelling']);
const terminal = new Set(['cancelled', 'error', 'done']);
const emptyDraft = () => ({ url: '', subdir: 'checkpoints', filename: '', sha256: '', size: '', overwrite: false,
  filenameTouched: false, subdirTouched: false, advanced: false });
let session;

function rowView(actions) {
  const name = el('strong', { class: 'dl-row-name num' });
  const state = el('span', { class: 'pill dl-state' });
  const progress = el('progress', { class: 'dl-progress', max: 100, 'aria-label': '下载进度' });
  const meta = el('p', { class: 'dl-row-meta num muted' });
  const error = el('p', { class: 'dl-row-error', hidden: true });
  const cancel = actions && button('取消', actions.cancel, { kind: 'btn-small' });
  const retry = actions && button('重试', actions.retry, { kind: 'btn-small' });
  const edit = actions && button('编辑参数', actions.edit, { kind: 'btn-small' });
  const controls = actions && el('div', { class: 'actions dl-row-actions' }, cancel, retry, edit);
  const root = el('li', { class: 'dl-row', tabindex: '-1' },
    el('div', { class: 'dl-row-head' }, name, state), progress, meta, error, controls);
  return { root, name, state, progress, meta, error, cancel, retry, edit, controls };
}

function renderRow(row, item, { armed = false, writing = false, connected = true, sending = false } = {}) {
  const focused = document.activeElement;
  row.root.dataset.state = item.state;
  row.name.textContent = item.path;
  row.state.textContent = labels[item.state];
  row.progress.hidden = item.state === 'queued' || item.state === 'cancelled' || item.state === 'error';
  if (Number.isFinite(item.percent)) row.progress.value = Math.max(0, Math.min(100, item.percent));
  else row.progress.removeAttribute('value');
  const info = [];
  if (Number.isFinite(item.bytes_downloaded)) info.push(byteSize(item.bytes_downloaded) +
    (Number.isFinite(item.total_bytes) ? ' / ' + byteSize(item.total_bytes) : ''));
  if (item.speed_bps > 0 && item.state === 'downloading') info.push(byteSize(item.speed_bps) + '/s');
  if (item.state === 'downloading' && Number.isFinite(item.percent)) info.push(item.percent.toFixed(1) + '%');
  row.meta.textContent = item.state === 'queued' ? '' : info.join(' · ');
  row.meta.hidden = !row.meta.textContent;
  row.error.hidden = item.state !== 'error';
  row.error.textContent = row.error.hidden ? '' : errorMessage(item.error_code ?? 'transfer_failed');
  if (row.cancel) {
    row.cancel.hidden = terminal.has(item.state);
    row.cancel.disabled = !connected || writing || item.state === 'cancelling';
    row.cancel.textContent = armed ? '确认取消' : item.state === 'cancelling' ? '正在取消' : '取消';
    row.cancel.dataset.armed = String(armed);
    row.retry.hidden = row.edit.hidden = !['error', 'cancelled'].includes(item.state);
    row.retry.disabled = !connected || sending;
    row.controls.hidden = row.cancel.hidden && row.retry.hidden;
    if (row.root.contains(focused) && (focused.hidden || focused.disabled)) row.root.focus({ preventScroll: true });
  }
}

function updateRows(parent, rows, items, create, render, fallbackFocus) {
  const focused = document.activeElement;
  const heldFocus = parent.contains(focused);
  const ids = new Set(items.map(item => item.id));
  for (const [id, row] of rows) {
    if (ids.has(id)) continue;
    row.root.remove();
    rows.delete(id);
  }
  let cursor = parent.firstElementChild;
  for (const item of items) {
    let row = rows.get(item.id);
    if (!row) {
      row = create(item.id);
      rows.set(item.id, row);
    }
    render(row, item);
    if (row.root !== cursor) parent.insertBefore(row.root, cursor);
    cursor = row.root.nextElementSibling;
  }
  if (heldFocus && !parent.contains(document.activeElement)) {
    if (parent.contains(focused) && !focused.hidden && !focused.disabled) focused.focus({ preventScroll: true });
    else fallbackFocus?.focus({ preventScroll: true });
  }
}

export function modelDownloader(refreshStatus) {
  let status, memory, appliedDraft, panel, listRequest, submitting, reconnecting, armed, armTimer;
  let disposed = false;
  const writings = new Set();
  const rows = new Map();
  const previewRows = new Map();
  const badge = el('span', { class: 'dl-btn-badge num', hidden: true });
  const trigger = button('拉取模型', () => open(), { glyph: 'download', kind: 'dl-trigger' });
  trigger.setAttribute('aria-haspopup', 'dialog');
  trigger.append(badge);
  const preview = el('ul', { class: 'dl-queue' });
  const seeAll = button('查看全部队列', () => open(true), { kind: 'btn-small btn-quiet' });
  const bento = el('section', { class: 'card section-card dl-bento-card', hidden: true },
    el('div', { class: 'section-heading' }, el('h2', {}, icon('download'), ' 模型下载'), seeAll), preview);

  const disk = el('span', { class: 'pill dl-disk num', hidden: true });
  const noticeText = el('p');
  const reconnect = button('重连 SSH', async () => {
    if (reconnecting) return;
    reconnecting = true;
    renderAvailability();
    try {
      await post('/session/reconnect', { force: false });
      await refreshStatus();
    } catch (error) {
      if (!disposed) showError(error.message);
    } finally {
      reconnecting = false;
      if (!disposed) renderAvailability();
    }
  }, { glyph: 'refresh', kind: 'btn-small' });
  const notice = el('div', { class: 'dl-notice', role: 'status', hidden: true }, noticeText, reconnect);
  const url = el('input', { type: 'text', inputmode: 'url', maxlength: 4096, autocomplete: 'off',
    spellcheck: 'false', placeholder: 'https://huggingface.co/…/resolve/…' });
  const source = el('p', { class: 'dl-source pill', hidden: true });
  const fixText = el('p');
  const fixUrl = button('修正链接', () => {
    const parsed = parseDownloadUrl(url.value);
    if (parsed.replacement) {
      url.value = parsed.replacement;
      changeUrl();
      url.focus();
    }
  }, { kind: 'btn-small' });
  const fix = el('div', { class: 'dl-notice', hidden: true }, fixText, fixUrl);
  const directory = el('select', {}, DIRECTORY_GROUPS.map(([group, options]) =>
    el('optgroup', { label: group }, options.map(([value, label]) => el('option', { value }, value + ' · ' + label)))));
  const inferred = el('span', { class: 'pill dl-inferred', hidden: true }, '已自动预选');
  const filename = el('input', { type: 'text', class: 'num', maxlength: 512, autocomplete: 'off', spellcheck: 'false',
    placeholder: 'model.safetensors' });
  const path = el('code', { class: 'dl-path num' });
  const split = button('自动拆分', () => {
    const target = splitTargetPrefix(filename.value);
    if (!target) return;
    directory.value = target.subdir;
    filename.value = target.filename;
    memory.draft.filenameTouched = memory.draft.subdirTouched = true;
    updateForm();
    filename.focus();
  }, { kind: 'btn-small btn-quiet' });
  const duplicate = el('div', { class: 'dl-notice', hidden: true }, el('p', {}, '文件名已包含模型目录。'), split);
  const sha256 = el('input', { type: 'text', class: 'num', maxlength: 64, autocomplete: 'off', spellcheck: 'false' });
  const size = el('input', { type: 'text', class: 'num', inputmode: 'numeric', maxlength: 16, autocomplete: 'off' });
  const overwrite = el('input', { type: 'checkbox' });
  const advanced = el('details', { class: 'dl-advanced' }, el('summary', {}, '高级选项'),
    el('div', { class: 'dl-advanced-fields' }, field('SHA-256', sha256), field('预期字节数', size),
      el('label', { class: 'check-row' }, overwrite, '覆盖已存在文件')));
  const error = el('p', { class: 'form-message', role: 'alert', hidden: true });
  const clear = button('清空', () => { resetDraft(); url.focus(); });
  const submit = el('button', { type: 'submit', class: 'btn btn-primary' }, icon('download'), '加入下载队列');
  const help = el('p', { class: 'dl-help muted' },
    '模型在 VM 内直连下载，不消耗本机流量；下载推进期间会自动保活防空闲停机，但硬 TTL 仍正常计时。');
  const form = el('form', { class: 'dl-form', novalidate: true },
    field('模型直链', url), source, fix, field('目标目录', directory), inferred, field('文件名', filename),
    path, duplicate, advanced, help, error, el('div', { class: 'dialog-actions' }, clear, submit));

  const queueHeading = el('h3', { tabindex: '-1' }, '下载队列');
  const empty = el('p', { class: 'muted dl-empty', hidden: true }, '暂无下载任务。');
  const queueError = el('p', { class: 'form-message', role: 'alert', hidden: true });
  const hint = el('p', { class: 'dl-done-hint', role: 'status', hidden: true },
    '已落盘到 VM，回到 ComfyUI 按 ', el('kbd', {}, 'R'), ' 或点击「Refresh」即可加载');
  const list = el('ul', { class: 'dl-queue', 'aria-label': '下载任务' });
  const dismiss = button('清空已结束', () => {
    for (const item of currentItems()) if (terminal.has(item.state)) memory.dismissedIds.add(item.id);
    drawQueue();
    if (dismiss.hidden) queueHeading.focus({ preventScroll: true });
  }, { kind: 'btn-small btn-quiet' });
  const queue = el('section', { class: 'dl-queue-section' },
    el('div', { class: 'section-heading' }, queueHeading, dismiss), hint, queueError, empty, list);

  function available() {
    return (status?.tunnel?.state ?? status?.tunnel_state) === 'CONNECTED' && status?.downloads_supported !== false;
  }

  function showError(message, target = error) {
    target.textContent = message;
    target.hidden = !message;
  }

  function renderAvailability() {
    const connected = (status?.tunnel?.state ?? status?.tunnel_state) === 'CONNECTED';
    const unsupported = status?.downloads_supported === false;
    notice.hidden = connected && !unsupported;
    const nextNotice = [!connected && 'SSH 隧道未连接，连接后即可加入或取消下载。',
      unsupported && errorMessage('vm_downloads_unsupported')].filter(Boolean).join(' ');
    if (noticeText.textContent !== nextNotice) noticeText.textContent = nextNotice;
    reconnect.hidden = connected;
    reconnect.disabled = reconnecting || !status?.session?.endpoint;
    submit.disabled = !available() || Boolean(submitting);
    clear.disabled = Boolean(submitting);
    const vmDisk = status?.vm_disk;
    disk.hidden = !Number.isFinite(vmDisk?.free_bytes) || !Number.isFinite(vmDisk?.total_bytes)
      || vmDisk.free_bytes < 0 || vmDisk.free_bytes > vmDisk.total_bytes;
    disk.textContent = disk.hidden ? '' : 'VM 可用磁盘 ' + byteSize(vmDisk.free_bytes);
    disk.title = disk.hidden ? '' : '总容量 ' + byteSize(vmDisk.total_bytes);
  }

  function updateForm() {
    const draft = memory.draft;
    Object.assign(draft, { url: url.value, subdir: directory.value, filename: filename.value,
      sha256: sha256.value, size: size.value, overwrite: overwrite.checked, advanced: advanced.open });
    const parsed = parseDownloadUrl(draft.url);
    const tokenStatus = parsed.token
      ? parsed.token + (status?.system?.tokens_configured?.[parsed.token] ? ' 已配置' : ' 未配置')
      : '无需令牌';
    source.hidden = !parsed.host;
    source.textContent = parsed.host ? parsed.host + ' · ' + tokenStatus : '';
    const needsManualName = Boolean(parsed.manualFilename && !draft.filename.trim());
    fix.hidden = !draft.url || !(parsed.error || needsManualName);
    fixUrl.hidden = !parsed.replacement;
    fixUrl.textContent = parsed.fix === 'fragment' ? '移除锚点' : '转为 /resolve/ 链接';
    fixText.textContent = ({
      fragment: '文件直链无需锚点，可以移除后继续。',
      resolve: '这是 Hugging Face 文件预览页，请改用下载链接。',
      'civitai-page': '这是 Civitai 模型详情页，请复制下载按钮的直链。',
    })[parsed.fix] ?? (needsManualName ? 'Civitai 下载地址使用模型编号，请手动填写文件名。'
      : parsed.error ? errorMessage(parsed.error) : '');
    inferred.hidden = draft.subdirTouched || !parsed.subdir || parsed.subdir !== draft.subdir;
    path.textContent = 'models/' + draft.subdir + '/' + (draft.filename || '…');
    duplicate.hidden = !splitTargetPrefix(draft.filename);
  }

  function changeUrl() {
    const parsed = parseDownloadUrl(url.value);
    if (!memory.draft.filenameTouched) filename.value = parsed.filename ?? '';
    if (!memory.draft.subdirTouched) directory.value = parsed.subdir ?? 'checkpoints';
    showError('');
    updateForm();
  }

  function fillDraft() {
    const draft = memory.draft;
    appliedDraft = draft;
    url.value = draft.url;
    directory.value = draft.subdir;
    filename.value = draft.filename;
    sha256.value = draft.sha256;
    size.value = draft.size;
    overwrite.checked = draft.overwrite;
    advanced.open = draft.advanced;
    updateForm();
  }

  function resetDraft() {
    memory.draft = emptyDraft();
    showError('');
    fillDraft();
  }

  function editDraft(payload) {
    const [subdir, ...parts] = (payload.path ?? '').split('/');
    memory.draft = { url: payload.url ?? '', subdir: SUBDIRS.has(subdir) ? subdir : 'checkpoints',
      filename: parts.join('/'), overwrite: Boolean(payload.overwrite), sha256: payload.sha256 ?? '',
      size: payload.size_bytes == null ? '' : String(payload.size_bytes), filenameTouched: true, subdirTouched: true,
      advanced: Boolean(payload.overwrite || payload.sha256 || payload.size_bytes) };
    showError('');
    fillDraft();
    if (panel?.root.open) url.focus();
  }

  function formPayload() {
    const parsed = parseDownloadUrl(url.value);
    if (parsed.error) throw new Error(errorMessage(parsed.error));
    if (!validTargetPath(directory.value, filename.value)) throw new Error(errorMessage('invalid_model_path'));
    const hash = sha256.value.trim();
    if (hash && !/^[a-f0-9]{64}$/i.test(hash)) throw new Error('SHA-256 必须为 64 位十六进制字符。');
    const expected = size.value.trim();
    if (expected && (!/^\d+$/.test(expected) || Number(expected) < 1 || Number(expected) > 2 ** 50)) {
      throw new Error('预期字节数必须为 1 至 2⁵⁰ 之间的整数。');
    }
    return { url: url.value, path: directory.value + '/' + filename.value, overwrite: overwrite.checked,
      ...(hash && { sha256: hash }), ...(expected && { size_bytes: Number(expected) }) };
  }

  function acceptResult(data, owner) {
    if (session === owner && data?.run_id === owner.runId) receiveEvent('model_downloads', data);
  }

  async function enqueue(payload, { fromForm = false } = {}) {
    if (!available() || submitting) return;
    const owner = memory;
    submitting = owner;
    renderAvailability();
    drawQueue();
    try {
      const data = await enqueueModelDownload(payload);
      if (session !== owner) return;
      if (data?.item?.id) owner.inputs.set(data.item.id, payload);
      if (fromForm) {
        owner.draft = emptyDraft();
        if (!disposed) {
          showError('');
          fillDraft();
        }
      }
      acceptResult(data, owner);
      if (!disposed && panel?.root.open && fromForm) url.focus();
    } catch (failure) {
      if (disposed || owner !== memory) return;
      if (failure.code === 'file_exists') {
        if (!fromForm) editDraft(payload);
        advanced.open = memory.draft.advanced = true;
        overwrite.focus();
      }
      if (failure.code === 'vm_downloads_unsupported') void refreshStatus().catch(() => {});
      showError(failure.message, fromForm || failure.code === 'file_exists' ? error : queueError);
    } finally {
      if (!disposed && submitting === owner) {
        submitting = null;
        renderAvailability();
        drawQueue();
      }
    }
  }

  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!available() || submitting) return;
    showError('');
    try { void enqueue(formPayload(), { fromForm: true }); }
    catch (failure) { showError(failure.message); }
  });
  url.addEventListener('input', changeUrl);
  directory.addEventListener('change', () => { memory.draft.subdirTouched = true; updateForm(); });
  filename.addEventListener('input', () => { memory.draft.filenameTouched = true; updateForm(); });
  for (const control of [size, sha256, overwrite]) control.addEventListener('input', updateForm);
  advanced.addEventListener('toggle', () => { if (memory && !disposed) updateForm(); });

  function currentItems() {
    return Array.isArray(status?.model_downloads) ? status.model_downloads : [];
  }

  function currentItem(id) {
    return currentItems().find(item => item.id === id);
  }

  function retryPayload(item) {
    return memory.inputs.get(item.id) ?? { url: item.display_url ?? '', path: item.path, overwrite: item.overwrite,
      sha256: item.sha256, size_bytes: item.size_bytes };
  }

  function makeRow(id) {
    return rowView({
      cancel: () => void cancelItem(id),
      retry: () => {
        const item = currentItem(id);
        if (!item) return;
        const payload = retryPayload(item);
        showError('', queueError);
        if (parseDownloadUrl(payload.url).error) {
          editDraft(payload);
          showError('请填写可下载的原始直链。');
          return;
        }
        void enqueue(payload);
      },
      edit: () => {
        const item = currentItem(id);
        if (item) editDraft(retryPayload(item));
      },
    });
  }

  function drawQueue() {
    if (!memory) return;
    const items = currentItems().filter(item => !(terminal.has(item.state) && memory.dismissedIds.has(item.id)));
    const count = items.filter(item => active.has(item.state) || item.state === 'queued').length;
    badge.hidden = count === 0;
    badge.textContent = count;
    badge.setAttribute('aria-label', count + ' 个未结束任务');
    trigger.dataset.active = String(count > 0);
    bento.hidden = trigger.hidden || !items.length;
    seeAll.hidden = items.length === 0;
    seeAll.textContent = items.length > 3 ? '查看全部队列 (' + items.length + ')' : '管理队列';
    empty.hidden = items.length > 0;
    dismiss.hidden = !items.some(item => terminal.has(item.state));
    hint.hidden = !items.some(item => item.state === 'done');
    updateRows(preview, previewRows, items.slice(0, 3), () => rowView(), renderRow);
    updateRows(list, rows, items, makeRow, (row, item) => renderRow(row, item, {
      armed: armed === item.id, connected: available(), writing: writings.has(item.id), sending: Boolean(submitting),
    }), queueHeading);
  }

  function disarm() {
    clearTimeout(armTimer);
    armed = null;
  }

  async function cancelItem(id) {
    const item = currentItem(id);
    if (!available() || writings.has(id) || !item || item.state === 'cancelling' || terminal.has(item.state)) return;
    if (active.has(item.state) && armed !== id) {
      disarm();
      armed = id;
      armTimer = setTimeout(() => { disarm(); drawQueue(); }, 4000);
      drawQueue();
      return;
    }
    const owner = memory;
    disarm();
    writings.add(id);
    showError('', queueError);
    drawQueue();
    try { acceptResult(await cancelModelDownload(id), owner); }
    catch (failure) { if (!disposed && owner === memory) showError(failure.message, queueError); }
    finally {
      writings.delete(id);
      if (!disposed && owner === memory) drawQueue();
    }
  }

  function open(jumpToQueue = false) {
    if (panel?.root.open || disposed || !memory) return;
    const layer = dialog('远程拉取模型', 'drawer dl-drawer');
    panel = layer;
    layer.titleNode.after(disk);
    layer.body.append(notice, form, queue);
    layer.root.addEventListener('keydown', event => {
      if (event.key === 'Escape' && armed) {
        event.preventDefault();
        event.stopPropagation();
        disarm();
        drawQueue();
      }
    });
    layer.root.addEventListener('close', () => {
      if (panel !== layer) return;
      panel = null;
      listRequest?.abort();
      disarm();
      drawQueue();
    }, { once: true });
    renderAvailability();
    drawQueue();
    layer.open(jumpToQueue ? queueHeading : url);
    if (!available()) return;
    listRequest?.abort();
    const request = new AbortController();
    const owner = memory;
    listRequest = request;
    void getSessionDownloads(request.signal).then(data => {
      if (!request.signal.aborted) acceptResult(data, owner);
    }).catch(failure => {
      if (!request.signal.aborted && !disposed && owner === memory) showError(failure.message, queueError);
    });
  }

  function render(next) {
    status = next;
    const runId = next.run_id;
    if (memory?.runId !== runId || !memory) {
      listRequest?.abort();
      disarm();
      writings.clear();
      submitting = null;
      if (session?.runId !== runId || !session) {
        session = { runId, draft: emptyDraft(), inputs: new Map(), dismissedIds: new Set(), states: new Map() };
      }
      memory = session;
      showError('', queueError);
      showError('');
      fillDraft();
    }
    if (appliedDraft !== memory.draft) fillDraft();
    const visible = !status.system?.driver || status.system.driver === 'comfyui';
    trigger.hidden = !visible;
    if (!visible) panel?.close();
    const states = new Map();
    for (const item of currentItems()) {
      const prev = memory.states.get(item.id);
      const notify = (active.has(prev) && terminal.has(item.state))
        || (prev === 'queued' && (item.state === 'done' || item.state === 'error'));
      if (notify) {
        const message = item.path + ' · ' + (item.state === 'error' ? errorMessage(item.error_code ?? 'transfer_failed') : labels[item.state]);
        toast(message, { kind: item.state === 'error' ? 'error' : 'info',
          container: panel?.root.open ? panel.root : document.body });
      }
      states.set(item.id, item.state);
    }
    memory.states = states;
    for (const id of memory.inputs.keys()) if (!states.has(id)) memory.inputs.delete(id);
    for (const id of memory.dismissedIds) if (!states.has(id)) memory.dismissedIds.delete(id);
    if (armed && !['downloading', 'verifying'].includes(states.get(armed))) disarm();
    renderAvailability();
    updateForm();
    drawQueue();
  }

  return { trigger, bento, render, dispose() {
    disposed = true;
    panel?.close();
    panel = null;
    listRequest?.abort();
    disarm();
    rows.clear();
    previewRows.clear();
    writings.clear();
  } };
}
