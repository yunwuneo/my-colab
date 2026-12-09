const form = document.getElementById('login-form');
const password = document.getElementById('password');
const submit = form.querySelector('button');
const message = document.getElementById('login-message');
const card = document.getElementById('login-card');
const subtitle = document.getElementById('entry-subtitle');
const banner = document.getElementById('auth-banner');
const bannerMessage = document.getElementById('auth-banner-message');
const bannerLocal = document.getElementById('auth-banner-local');
const providersFallback = document.getElementById('providers-fallback');
const providersSkeleton = document.getElementById('providers-skeleton');
const providersRetry = document.getElementById('providers-retry');
const unavailable = document.getElementById('entry-unavailable');
const unavailableRetry = document.getElementById('unavailable-retry');
const oidcSection = document.getElementById('oidc-section');
const oidcLogin = document.getElementById('oidc-login');
const oidcLabel = document.getElementById('oidc-label');
const oidcHint = document.getElementById('oidc-hint');
const oidcSpinner = document.getElementById('oidc-spinner');
const localSection = document.getElementById('local-section');
const localToggle = document.getElementById('local-toggle');
const fallback = '/_colab/';
const OIDC_LOGIN_PATH = '/_colab/api/auth/oidc/login';
const OIDC_ERROR_MESSAGES = {
  oidc_access_denied: { kind: 'info', text: '已取消登录授权，如需进入控制台请重新发起登录。' },
  oidc_forbidden: { kind: 'error', text: '当前账号没有此控制台的访问权限，请联系管理员。' },
  oidc_state_invalid: { kind: 'error', text: '登录状态无效或已失效，请重新登录。' },
  oidc_state_expired: { kind: 'error', text: '登录授权已超时，请重新登录。' },
  oidc_callback_invalid: { kind: 'error', text: '认证回调参数无效或不完整，请重新登录。' },
  oidc_invalid_token: { kind: 'error', text: '身份校验未通过，请重新登录。' },
  oidc_token_exchange_failed: { kind: 'error', suggestLocal: true, text: '向 {name} 验证登录凭据失败，请稍后重试。' },
  oidc_userinfo_failed: { kind: 'error', suggestLocal: true, text: '获取 {name} 账号信息失败，请稍后重试。' },
  oidc_discovery_failed: { kind: 'error', suggestLocal: true, text: '{name} 服务暂不可用，请稍后重试。' },
  oidc_jwks_failed: { kind: 'error', suggestLocal: true, text: '{name} 密钥校验服务暂不可用，请稍后重试。' },
  oidc_provider_error: { kind: 'error', suggestLocal: true, text: '{name} 返回认证错误，请稍后重试。' },
  oidc_disabled: { kind: 'info', suggestLocal: true, text: '当前未启用 {name} 登录。' },
  oidc_rate_limited: { kind: 'error', text: '登录请求过于频繁，请稍后再试。' },
};
const unknownError = { kind: 'error', text: '统一登录未能完成，请重试。如持续失败，请联系管理员查看日志。' };
const initialQuery = new URLSearchParams(location.search);
const errorCode = initialQuery.get('error');
const authError = errorCode === null ? null
  : Object.hasOwn(OIDC_ERROR_MESSAGES, errorCode) ? OIDC_ERROR_MESSAGES[errorCode] : unknownError;
let currentDisplayName = 'SSO';
let oidcBusyTimeout;

function nextPath(candidate = initialQuery.get('next')) {
  if (!candidate || candidate.length > 4096) return fallback;
  let decoded = candidate;
  for (let i = 0; i < 5; i++) {
    if (!decoded.startsWith('/') || decoded.startsWith('//') || decoded.includes('\\') ||
        /[\u0000-\u0020\u007f]/.test(decoded)) return fallback;
    let next;
    try { next = decodeURIComponent(decoded); } catch { return fallback; }
    if (next === decoded) {
      const path = new URL(decoded.replace(/\/{2,}/g, '/'), location.origin).pathname.replace(/\/+$/, '');
      return path === '/_colab/login' || path.startsWith('/_colab/api/auth/oidc') ? fallback : candidate;
    }
    decoded = next;
  }
  return fallback;
}

if (initialQuery.has('error') || initialQuery.has('error_description')) {
  const safeQuery = new URLSearchParams();
  if (initialQuery.has('next') && nextPath() === initialQuery.get('next')) safeQuery.set('next', nextPath());
  history.replaceState(history.state, '', location.pathname + (safeQuery.size ? '?' + safeQuery : '') + location.hash);
}

oidcLogin.href = OIDC_LOGIN_PATH + '?' + new URLSearchParams({ next: nextPath() });

function showLocal(expanded) {
  form.hidden = !expanded;
  localToggle.setAttribute('aria-expanded', String(expanded));
  bannerLocal.hidden = expanded || !authError?.suggestLocal || card.dataset.mode !== 'dual';
}

function renderMode(mode, name = 'SSO') {
  const dual = mode === 'dual';
  const local = dual || mode === 'local-only' || mode === 'degraded-local';
  const oidc = dual || mode === 'oidc-only';
  currentDisplayName = name;
  card.dataset.mode = mode;
  providersSkeleton.hidden = mode !== 'loading';
  providersFallback.hidden = mode !== 'degraded-local';
  unavailable.hidden = mode !== 'unavailable';
  oidcSection.hidden = !oidc;
  localSection.hidden = !local;
  localToggle.hidden = !dual;
  showLocal(local && !dual);
  subtitle.textContent = mode === 'local-only' ? '输入控制台密码，管理 Colab GPU 与 ComfyUI 出图。'
    : '管理 Colab GPU 与 ComfyUI 出图。';
  oidcLabel.textContent = `使用 ${currentDisplayName} 登录`;
  oidcHint.textContent = mode === 'oidc-only' ? '此控制台使用 ' + name + ' 账号登录。' : '将跳转至 ' + name + ' 完成登录。';
  banner.hidden = !authError || mode === 'loading';
  if (!banner.hidden) {
    banner.dataset.kind = authError.kind;
    bannerMessage.setAttribute('role', authError.kind === 'error' ? 'alert' : 'status');
    bannerMessage.textContent = authError.text.replace('{name}', () => name);
  }
}

async function loadProviders({ restoreFocus = false } = {}) {
  if (providersRequestPending) return;
  providersRequestPending = true;
  renderMode('loading');
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch('/_colab/api/auth/providers', {
      credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' },
      signal: controller.signal,
    });
    if (!response.ok) throw new Error();
    const data = await response.json();
    const local = data?.local?.enabled;
    const oidc = data?.oidc?.enabled;
    if (typeof local !== 'boolean' || typeof oidc !== 'boolean') throw new Error();
    const name = typeof data.oidc.display_name === 'string' && data.oidc.display_name.trim() || 'SSO';
    if (oidc) renderMode(local ? 'dual' : 'oidc-only', name);
    else renderMode(local ? 'local-only' : 'unavailable', name);
    if (!restoreFocus && local && !oidc && !authError && document.activeElement === document.body) password.focus();
  } catch {
    renderMode('degraded-local');
  } finally {
    clearTimeout(timeout);
    providersRequestPending = false;
  }
  if (restoreFocus) {
    const primaryControl = {
      dual: oidcLogin, 'oidc-only': oidcLogin, 'local-only': password,
      'degraded-local': providersRetry, unavailable: unavailableRetry,
    };
    primaryControl[card.dataset.mode].focus();
  }
}

let providersRequestPending = false;
providersRetry.addEventListener('click', () => loadProviders({ restoreFocus: true }));
unavailableRetry.addEventListener('click', () => loadProviders({ restoreFocus: true }));
localToggle.addEventListener('click', () => {
  showLocal(form.hidden);
  if (!form.hidden) password.focus();
});
bannerLocal.addEventListener('click', () => {
  showLocal(true);
  password.focus();
});

function setOIDCBusy(busy) {
  oidcSpinner.hidden = !busy;
  if (busy) {
    oidcLogin.setAttribute('aria-disabled', 'true');
    oidcLogin.setAttribute('aria-busy', 'true');
    oidcLabel.textContent = `正在跳转至 ${currentDisplayName}…`;
    oidcBusyTimeout = setTimeout(() => setOIDCBusy(false), 15000);
  } else {
    clearTimeout(oidcBusyTimeout);
    oidcLogin.removeAttribute('aria-disabled');
    oidcLogin.removeAttribute('aria-busy');
    oidcLabel.textContent = `使用 ${currentDisplayName} 登录`;
  }
}

oidcLogin.addEventListener('click', event => {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  if (!oidcSpinner.hidden) event.preventDefault();
  else setOIDCBusy(true);
});
window.addEventListener('pageshow', () => setOIDCBusy(false));
void loadProviders();

function cooldown(value) {
  const date = value && !/^\d+$/.test(value) ? Date.parse(value) : NaN;
  const seconds = Number.isFinite(date) ? Math.ceil((date - Date.now()) / 1000) : Number(value) || 900;
  const end = Date.now() + Math.max(1, seconds) * 1000;
  message.setAttribute('aria-live', 'off');
  const tick = () => {
    const left = Math.max(0, Math.ceil((end - Date.now()) / 1000));
    message.textContent = left ? '尝试次数过多，请在 ' + left + ' 秒后重试。' : '现在可以重试。';
    if (left) setTimeout(tick, 1000);
    else {
      message.setAttribute('aria-live', 'polite');
      submit.disabled = false;
      password.focus();
    }
  };
  tick();
}

submit.disabled = false;
form.addEventListener('submit', async event => {
  event.preventDefault();
  if (submit.disabled) return;
  submit.disabled = true;
  message.textContent = '';
  form.removeAttribute('data-invalid');
  password.removeAttribute('aria-invalid');
  let waiting = false;
  try {
    const response = await fetch('/_colab/api/auth/login', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'my-colab' },
      body: JSON.stringify({ password: password.value }),
    });
    if (response.ok) {
      waiting = true;
      location.replace(nextPath());
    } else if (response.status === 429) {
      waiting = true;
      cooldown(response.headers.get('Retry-After'));
    } else if (response.status === 401) {
      message.textContent = '密码错误，请重新输入。';
      password.setAttribute('aria-invalid', 'true');
      form.setAttribute('data-invalid', '');
      password.focus();
      password.select();
    } else if (response.status === 403 && (await response.json().catch(() => null))?.error === 'local_auth_disabled') {
      message.textContent = '本地密码登录已关闭，请刷新页面后重试。';
    } else {
      message.textContent = '暂时无法登录，请稍后重试。';
    }
  } catch {
    message.textContent = '无法连接控制面，请检查网络后重试。';
  } finally {
    if (!waiting) submit.disabled = false;
  }
});
