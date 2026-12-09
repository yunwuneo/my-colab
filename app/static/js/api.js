const PREFIX = '/_colab/api';
const retryUntil = new Map();
const emergency = /^\/(?:(?:session|slots\/(?:image|text))\/(?:stop|cancel)|chat\/conversations\/[^/]+\/stop|orphans\/[^/]+\/destroy|auth\/logout)$/;

const messages = {
  preset_tokens_missing: '此预设需要配置下载令牌。',
  session_active: '已有实例或生命周期操作正在进行。',
  no_active_session: '没有可操作的运行时。',
  no_active_tunnel: '没有可重连的 SSH 隧道。',
  no_tunnel: '没有可重连的 SSH 隧道。',
  too_many_assignments: 'Colab 分配额度已满，请检查现有实例。',
  adc_invalid: 'Colab 凭证文件格式无效，请重新授权。',
  adc_missing: '请在系统页配置 Colab OAuth 凭证。',
  adc_refresh_failed: 'Colab 授权无法刷新，请重新授权。',
  colab_read_timeout: '等待 Colab 响应超时。',
  colab_transport_error: '无法连接 Colab，请检查代理和网络。',
  colab_request_failed: 'Colab 请求失败，请稍后重试。',
  colab_worker_failed: 'Colab 后台进程失败。',
  colab_exec_failed: '在 Colab 运行时执行初始化命令失败。',
  colab_agent_token_upload_failed: 'VM 代理令牌上传失败。',
  unexpected_kernel_input_request: 'Colab 初始化收到意外的输入请求。',
  session_name_exists: '该运行时名称已存在，请使用其他名称。',
  session_start_failed: '运行时启动失败，请查看控制面日志。',
  gpu_candidates_exhausted: '候选 GPU 均未能分配，请调整候选列表后重试。',
  ambiguous_assignment: 'Colab 返回多个新实例，无法确认本次分配。',
  nothing_to_cancel: '当前没有可取消的启动操作。',
  runtime_cleanup_unconfirmed: '运行时清理尚未确认，请重新扫描。',
  runtime_disappeared: 'Colab 运行时已失联或被释放。',
  runtime_not_found: '找不到该 Colab 实例。',
  runtime_not_ready: '运行时尚未就绪。',
  invalid_endpoint: '运行时 endpoint 无效。',
  managed_runtime_missing: '待接管的 Colab 实例已不存在。',
  managed_runtime_probe_required: '请先探测该实例，确认由 my-colab 管理。',
  adopt_failed: '接管失败，请查看运行时状态与控制面日志。',
  bootstrap_failed: 'VM 初始化失败，请查看初始化日志。',
  bootstrap_timeout: '等待 VM 初始化超时。',
  bootstrap_status_missing: 'VM 缺少可恢复的初始化状态。',
  ssh_session_missing: '本地缺少 Colab SSH 会话记录。',
  ssh_launch_failed: '本机无法启动 SSH 进程。',
  ssh_tunnel_timeout: '等待 SSH 隧道响应超时。',
  ssh_tunnel_unavailable: 'SSH 隧道暂不可用。',
  ssh_429: 'Colab 已有 SSH 连接，隧道正在尝试恢复。',
  ssh_keypair_incomplete: '本机 SSH 密钥对不完整。',
  ssh_key_invalid: '本机 SSH 密钥格式无效。',
  ssh_keygen_failed: '无法生成本机 SSH 密钥。',
  vm_agent_unavailable: 'VM 遥测暂不可用。',
  vm_downloads_unsupported: '此 VM 的代理版本暂不支持远程下载。下次启动运行时后即可使用。',
  downloads_unsupported_for_driver: '当前工作负载不支持远程拉取模型。',
  invalid_request: '下载请求无效，请检查填写的参数。',
  invalid_download_url: '请输入白名单来源的 HTTPS 直链，且不带账号密码、非标准端口或锚点。',
  url_secret_query_forbidden: '链接包含令牌、签名或其他敏感参数。请使用原始直链，令牌由控制面提供。',
  invalid_model_path: '目标路径无效，请检查目录、文件名及长度。',
  invalid_tokens: '控制面配置的下载令牌格式无效。',
  body_too_large: '下载请求内容超过大小限制。',
  file_exists: 'VM 中已存在同名文件。可更改文件名或勾选覆盖。',
  download_path_conflict: '已有下载任务写入同一目标路径。',
  download_id_conflict: '下载任务编号已存在，请重新提交。',
  download_queue_full: '下载队列已满，请等待任务完成后重试。',
  download_not_found: '找不到该下载任务。',
  download_already_finished: '该下载任务已经结束。',
  insufficient_disk_space: 'VM 可用磁盘空间不足。',
  http_auth_failed: '来源网站拒绝访问，请检查模型权限与令牌配置。',
  http_not_found: '来源网站找不到该文件，请检查直链。',
  http_rate_limited: '来源网站限制了下载频率，请稍后重试。',
  download_timeout: '下载超时，请检查链接和来源网站的传输速度。',
  too_many_redirects: '下载链接重定向次数过多。',
  redirect_host_blocked: '下载链接跳转到未允许的域名。',
  non_public_address: '下载域名解析到了非公网地址。',
  dns_resolution_failed: 'VM 无法解析下载域名。',
  unexpected_html_response: '来源网站返回了网页，请换用文件直链。',
  empty_file: '下载得到的文件为空。',
  size_mismatch: '下载大小与预期字节数不一致。',
  sha256_mismatch: '下载文件的 SHA-256 校验失败。',
  invalid_destination: 'VM 中的目标路径不安全或不可用。',
  transfer_failed: '模型传输失败，请检查直链后重试。',
  worker_stopped: '下载进程已停止，请重试。',
  output_sync_unavailable: '当前无法同步出图。',
  artifact_not_found: '本地文件记录已被删除。',
  artifact_file_missing: '找不到本地出图文件。',
  invalid_artifact_id: '出图 ID 无效。',
  preset_exists: '该预设 ID 已存在。',
  preset_not_found: '找不到该预设。',
  preset_id_mismatch: '预设 ID 与请求不一致。',
  builtin_preset_read_only: '内置预设为只读。',
  oauth_flow_missing: '找不到授权请求，请重新开始授权。',
  oauth_flow_mismatch: '授权请求已变化，请重新开始授权。',
  oauth_flow_expired: '授权请求已过期，请重新开始授权。',
  oauth_exchange_failed: '授权交换失败，请检查粘贴内容后重新授权。',
  invalid_credentials: '用户名或密码无效。',
  login_rate_limited: '登录尝试过于频繁，请稍后重试。',
  unauthorized: '登录会话已失效，请重新登录。',
  origin_forbidden: '当前访问地址与控制台配置不匹配。',
  csrf_header_required: '请求来源校验失败，请刷新页面。',
  upload_too_large: '上传超过大小限制。',
  invalid_content_length: '上传大小标头无效。',
  upstream_unavailable: '无法连接 Colab 上的应用。',
  not_found: '找不到请求的资源。',
  internal_error: '控制面处理失败，请查看日志。',
  conversation_not_found: '找不到该对话。',
  message_not_found: '找不到该消息。',
  text_preset_required: '请选择文本预设。',
  invalid_message_role: '目标消息角色不支持此操作。',
  slot_mismatch: '请求槽位与目标路径不一致。',
  invalid_log_stream_for_slot: '当前槽位不支持所选日志流。',
  ctx_size_requires_llama_cpp: '仅 llama.cpp 预设支持设置上下文长度。',
  client_disconnected: '浏览器连接已断开。',
  generation_in_progress: '文本运行时正在生成，请先停止或等待本次回复。',
  text_runtime_not_ready: '文本运行时尚未就绪。',
  context_length_exceeded: '对话超过模型上下文长度。',
  model_loading_or_busy: '模型正在载入或正忙，请稍后重试。',
  generation_timeout: '生成超时。',
  upstream_disconnected: '生成连接中断。',
  generation_failed: '生成失败。',
  invalid_message_content: '请输入有效的消息内容。',
  request_body_too_large: '对话请求超过大小限制。',
  slot_driver_mismatch: '预设驱动与所选槽位不匹配。',
  validation_error: '有字段未通过校验，请检查输入。',
};

export function redirectToLogin() {
  const next = location.pathname + location.search + location.hash;
  location.replace('/_colab/login?' + new URLSearchParams({ next }));
}

export function errorMessage(code) {
  if (typeof code === 'string' && /^colab_http_\d+$/.test(code)) return 'Colab 返回 HTTP ' + code.slice('colab_http_'.length) + '。';
  return Object.hasOwn(messages, code) ? messages[code] : String(code ?? '未知错误');
}

function retryAfter(value) {
  if (value && /^\d+$/.test(value)) return Math.max(1, Number(value));
  const date = value ? Date.parse(value) : NaN;
  return Number.isFinite(date) ? Math.max(1, Math.ceil((date - Date.now()) / 1000)) : 5;
}

export class ApiError extends Error {
  constructor(status, payload, retrySeconds = 0) {
    const code = payload?.error ?? (typeof payload?.detail === 'string' ? payload.detail : undefined);
    const fields = Array.isArray(payload?.detail) ? payload.detail.map(item => item.loc?.slice(1).join('.')).filter(Boolean) : [];
    const message = status === 429 ? '请求过于频繁，' + retrySeconds + ' 秒后可重试。'
      : (code ? errorMessage(code) : '请求失败 (' + status + ')') + (fields.length ? ' ' + fields.join('、') : '');
    super(message);
    this.status = status;
    this.code = code;
    this.retrySeconds = retrySeconds;
    this.retryAfter = retrySeconds;
    this.detail = payload?.detail;
    this.conversation_id = payload?.conversation_id;
    this.message_id = payload?.message_id;
  }
}

export async function api(path, { method = 'GET', data, signal } = {}) {
  method = method.toUpperCase();
  const isWrite = !['GET', 'HEAD'].includes(method);
  const pathname = path.split(/[?#]/, 1)[0];
  const endpointKey = method + ' ' + pathname;
  const cooldown = !emergency.test(pathname);
  const now = Date.now();
  for (const [key, until] of retryUntil) if (until <= now) retryUntil.delete(key);
  const until = cooldown ? retryUntil.get(endpointKey) : undefined;
  if (until !== undefined) throw new ApiError(429, null, Math.ceil((until - now) / 1000));
  const headers = { Accept: 'application/json' };
  if (isWrite) headers['X-Requested-With'] = 'my-colab';
  if (data !== undefined) headers['Content-Type'] = 'application/json';
  let response;
  try {
    response = await fetch(PREFIX + path, {
      method, headers, credentials: 'same-origin', signal, cache: 'no-store',
      body: data === undefined ? undefined : JSON.stringify(data),
    });
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new Error('无法连接控制面，请检查网络后重试。', { cause: error });
  }
  if (response.status === 401) {
    let payload = await response.json().catch(() => null);
    if (payload?.error === 'unauthorized') redirectToLogin();
    throw new ApiError(401, payload);
  }
  if (response.status === 204) return null;
  const payload = await response.json().catch(() => null);
  if (response.ok) return payload;
  const retrySeconds = response.status === 429 ? retryAfter(response.headers.get('Retry-After')) : 0;
  if (cooldown && retrySeconds) retryUntil.set(endpointKey, Date.now() + retrySeconds * 1000);
  throw new ApiError(response.status, payload, retrySeconds);
}

export function post(path, data) {
  return api(path, { method: 'POST', data });
}

export function getSessionDownloads(signal) {
  return api('/session/downloads', { signal });
}

export function enqueueModelDownload(payload) {
  return post('/session/downloads', payload);
}

export function cancelModelDownload(id) {
  return post('/session/downloads/' + encodeURIComponent(id) + '/cancel');
}

function query(path, options) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(options)) {
    if (value != null) params.set(key, value);
  }
  return params.size ? path + '?' + params : path;
}

const slotPath = (slot, operation) => '/slots/' + encodeURIComponent(slot) + '/' + operation;
export const startSlot = (slot, payload) => post(slotPath(slot, 'start'), payload);
export const cancelSlot = slot => post(slotPath(slot, 'cancel'));
export const stopSlot = (slot, payload) => post(slotPath(slot, 'stop'), payload);
export const keepaliveSlot = (slot, extendSeconds) => post(slotPath(slot, 'keepalive'), { extend_seconds: extendSeconds });
export const reconnectSlot = (slot, force = false) => post(slotPath(slot, 'reconnect'), { force });
export const fetchLogs = (stream, offset, limit, slot) => api(query('/logs', { stream, offset, limit, slot }));
export const adoptOrphan = (endpoint, slot) => post(query('/orphans/' + encodeURIComponent(endpoint) + '/adopt', { slot }));
export const fetchPresets = ({ driver, slot } = {}) => api(query('/presets', { driver, slot }));

const CONVERSATIONS = '/chat/conversations';
export const conversationPath = id => CONVERSATIONS + '/' + encodeURIComponent(id);
export const chatStatus = () => api('/chat/status');
export function listConversations({ q, archived, limit, offset } = {}, signal) {
  if (typeof archived === 'boolean') archived = Number(archived);
  return api(query(CONVERSATIONS, { q, archived, limit, offset }), { signal });
}
export const createConversation = payload => post(CONVERSATIONS, payload);
export function getConversation(id, { limit, before_seq } = {}, signal) {
  return api(query(conversationPath(id), { limit, before_seq }), { signal });
}
export const updateConversation = (id, data) => api(conversationPath(id), { method: 'PATCH', data });
export const deleteConversation = id => api(conversationPath(id), { method: 'DELETE' });
export const stopConversation = id => post(conversationPath(id) + '/stop');
export const exportConversationUrl = (id, format, includeReasoning) => PREFIX +
  query(conversationPath(id) + '/export', { format, include_reasoning: Number(Boolean(includeReasoning)) });

export async function streamChat(url, payload, { signal, onEvent } = {}) {
  const path = url.startsWith(PREFIX + '/') ? url : PREFIX + url;
  if (!path.startsWith(PREFIX + CONVERSATIONS + '/')) throw new TypeError('Invalid chat stream endpoint');
  let response;
  try {
    response = await fetch(path, {
      method: 'POST', signal, cache: 'no-store', credentials: 'same-origin',
      headers: { Accept: 'text/event-stream', 'Content-Type': 'application/json', 'X-Requested-With': 'my-colab' },
      body: JSON.stringify(payload),
    });
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new Error('无法连接控制面，请检查网络后重试。', { cause: error });
  }
  if (response.status !== 200) {
    const detail = await response.json().catch(() => null);
    if (response.status === 401 && detail?.error === 'unauthorized') redirectToLogin();
    const retry = response.headers.get('Retry-After');
    const wait = retry || response.status === 429 ? retryAfter(retry) : 0;
    throw new ApiError(response.status, detail, wait);
  }
  if (!response.body || !response.headers.get('Content-Type')?.startsWith('text/event-stream')) {
    throw new Error('未收到生成事件流。');
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let event = '';
  let data = [];
  let terminal = false;

  function line(value) {
    if (!value) {
      if (data.length) {
        const type = event || 'message';
        const payload = JSON.parse(data.join('\n'));
        terminal = type === 'done' || type === 'error';
        onEvent?.(type, payload);
      }
      event = '';
      data = [];
      return;
    }
    if (value.startsWith(':')) return;
    const separator = value.indexOf(':');
    const field = separator < 0 ? value : value.slice(0, separator);
    const text = separator < 0 ? '' : value.slice(separator + 1).replace(/^ /, '');
    if (field === 'event') event = text;
    if (field === 'data') data.push(text);
  }

  try {
    while (!terminal) {
      let next;
      try {
        next = await reader.read();
      } catch (error) {
        if (error.name === 'AbortError') throw error;
        throw new Error('生成连接中断，请检查网络后重试。', { cause: error });
      }
      buffer += next.done ? decoder.decode() : decoder.decode(next.value, { stream: true });
      let start = 0;
      for (const ending of buffer.matchAll(/\r\n|\r|\n/g)) {
        if (!next.done && ending[0] === '\r' && ending.index === buffer.length - 1) break;
        line(buffer.slice(start, ending.index));
        start = ending.index + ending[0].length;
        if (terminal) break;
      }
      buffer = buffer.slice(start);
      if (next.done) {
        if (!terminal) throw new Error('生成连接中断。');
        break;
      }
    }
  } finally {
    void reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}
