const PREFIX = '/_colab/api';
const retryUntil = new Map();
const emergency = /^\/(?:session\/(?:stop|cancel)|orphans\/[^/]+\/destroy|auth\/logout)$/;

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
    const code = payload?.error;
    const fields = Array.isArray(payload?.detail) ? payload.detail.map(item => item.loc?.slice(1).join('.')).filter(Boolean) : [];
    const message = status === 429 ? '请求过于频繁，' + retrySeconds + ' 秒后可重试。'
      : (code ? errorMessage(code) : '请求失败 (' + status + ')') + (fields.length ? ' ' + fields.join('、') : '');
    super(message);
    this.status = status;
    this.code = code;
    this.retrySeconds = retrySeconds;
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
