const form = document.getElementById('login-form');
const password = document.getElementById('password');
const submit = form.querySelector('button');
const message = document.getElementById('login-message');
const fallback = '/_colab/';

function nextPath() {
  const candidate = new URLSearchParams(location.search).get('next');
  if (!candidate || candidate.length > 4096) return fallback;
  let decoded = candidate;
  for (let i = 0; i < 5; i++) {
    if (!decoded.startsWith('/') || decoded.startsWith('//') || decoded.includes('\\') ||
        /[\u0000-\u0020\u007f]/.test(decoded)) return fallback;
    if (!decoded.includes('%')) return candidate;
    let next;
    try { next = decodeURIComponent(decoded); } catch { return fallback; }
    if (next === decoded) return candidate;
    decoded = next;
  }
  return fallback;
}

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
    } else {
      message.textContent = '暂时无法登录，请稍后重试。';
    }
  } catch {
    message.textContent = '无法连接控制面，请检查网络后重试。';
  } finally {
    if (!waiting) submit.disabled = false;
  }
});
