import { api, post } from '../api.js';
import { authLabel, button, detailList, el, gib, heading, icon, tunnelLabel } from '../utils/format.js';
import { openOAuthWizard } from './oauth_wizard.js';
import { toast, withButton } from './toast.js';

let fingerprint;

function card(title, glyph, ...children) {
  return el('section', { class: 'card section-card stack' }, el('h2', {}, icon(glyph), ' ', title), children);
}

export function systemView(refreshStatus) {
  const oauthDetails = el('div');
  const keyDetails = el('div');
  const proxyDetails = el('div');
  const diskDetails = el('div');
  const message = el('p', { class: 'muted', role: 'status' });
  const ssh = button('初始化 / 查看指纹', event => withButton(event, async () => {
    const result = await post('/system/ssh-key/ensure');
    fingerprint = result.fingerprint;
    account = { ...account, ssh_key_present: true };
    drawAccount();
    toast('SSH 公钥指纹已更新。');
  }), { glyph: 'key' });
  const renew = button('授权 / 续期', () => openOAuthWizard(async () => {
    await refreshStatus();
    await readAccount();
  }), { kind: 'btn-primary', glyph: 'external' });
  const notify = el('input', { type: 'checkbox', checked: localStorage.getItem('my-colab-notify') === 'on' });
  const logout = button('退出登录', event => withButton(event, async () => {
    await post('/auth/logout');
    location.replace('/_colab/login');
  }), { kind: 'btn-quiet' });
  const username = el('span', { class: 'system-user-name' });
  const loginMethod = el('span');
  const user = el('span', { class: 'pill system-user', hidden: true }, username, loginMethod);
  const accountActions = el('div', { class: 'system-account' }, user, logout);
  const root = el('div', {}, heading('系统设置', '管理账户凭证、连接与主机资源。', accountActions),
    el('div', { class: 'system-grid' },
      card('Colab OAuth', 'key', oauthDetails, el('div', { class: 'actions' }, renew,
        button('检查授权', event => withButton(event, readAccount), { glyph: 'refresh', kind: 'btn-quiet' }))),
      card('SSH 密钥', 'link', keyDetails, el('div', { class: 'actions' }, ssh)),
      card('代理与通知', 'settings', proxyDetails, el('label', { class: 'check-row' }, notify, '空闲不足 2 分钟时发送桌面通知'), message),
      card('磁盘与版本', 'disk', diskDetails)));
  const controller = new AbortController();
  let account;
  let activeStatus;
  let readonlyRequest = 0;

  function drawAccount() {
    const authentication = account?.auth_state ?? activeStatus?.auth_state;
    oauthDetails.replaceChildren(detailList([
      ['状态', authLabel[authentication] ?? '正在检查'],
      ['凭证', account?.adc_present === undefined ? '—' : account.adc_present ? '已保存' : '未配置'],
      ['Google 账号', account?.whoami?.email ?? '—'],
    ]));
    keyDetails.replaceChildren(detailList([
      ['Ed25519 公钥', account?.ssh_key_present === undefined ? '—' : account.ssh_key_present ? '已存在' : '尚未初始化'],
      ['SHA-256 指纹', el('code', { class: 'num' }, fingerprint ?? '—')],
    ]));
  }

  async function readAccount() {
    const sequence = ++readonlyRequest;
    const result = await api('/colab-auth/status', { signal: controller.signal });
    if (sequence === readonlyRequest && !controller.signal.aborted) {
      account = result;
      drawAccount();
    }
  }

  notify.addEventListener('change', async () => {
    let enabled = notify.checked;
    if (enabled) {
      notify.disabled = true;
      try {
        enabled = typeof Notification !== 'undefined' && await Notification.requestPermission() === 'granted';
      } catch { enabled = false; }
      notify.disabled = false;
    }
    notify.checked = enabled;
    localStorage.setItem('my-colab-notify', enabled ? 'on' : 'off');
    message.textContent = enabled ? '桌面通知已启用。' : '桌面通知未启用。';
  });

  drawAccount();
  void readAccount().catch(error => { if (error.name !== 'AbortError') toast(error.message, { kind: 'error' }); });
  void api('/auth/me', { signal: controller.signal }).then(auth => {
    if (controller.signal.aborted || typeof auth?.username !== 'string' || !auth.username) return;
    username.textContent = auth.username;
    user.title = auth.username;
    const methodLabel = auth.auth_method === 'oidc' ? '· OIDC' : auth.auth_method === 'local' ? '· 本地' : '';
    loginMethod.textContent = methodLabel;
    loginMethod.hidden = !methodLabel;
    user.hidden = false;
  }).catch(() => {});

  return {
    root,
    render(snapshot) {
      const { status, connection } = snapshot;
      activeStatus = status;
      drawAccount();
      const system = status?.system;
      proxyDetails.replaceChildren(detailList([
        ['控制面地址', el('span', { class: 'num' }, location.host)],
        ['生图隧道', tunnelLabel[status?.slots?.image?.tunnel_state ?? status?.tunnel_state] ?? '—'],
        ['文本隧道', tunnelLabel[status?.slots?.text?.tunnel_state] ?? '—'],
        ['遥测连接', { live: '实时 SSE', polling: '状态轮询', offline: '重连中', connecting: '连接中' }[connection]],
        ['服务重启自动接管', system ? system.auto_adopt ? '开启' : '关闭' : '—'],
        ['服务退出停止实例', system ? system.stop_on_shutdown ? '开启' : '关闭' : '—'],
      ]));
      diskDetails.replaceChildren(detailList([
        ['输出盘已用', el('span', { class: 'num' }, gib(status?.disk?.used_bytes))],
        ['输出盘可用 / 总量', el('span', { class: 'num' }, gib(status?.disk?.free_bytes) + ' / ' + gib(status?.disk?.total_bytes))],
        ['版本', 'my-colab · Phase 2'],
      ]));
    },
    dispose() { controller.abort(); },
  };
}
