import { adoptOrphan, api, post } from '../api.js';
import { confirmAction } from '../utils/a11y.js';
import { button, el, hasBillingWarning, icon, uncleanedEndpoints } from '../utils/format.js';
import { toast, withButton } from './toast.js';

export function orphanBanner(root, refreshStatus) {
  let signature;
  return status => {
    const orphans = status?.orphans ?? [];
    const warning = hasBillingWarning(status);
    const endpoints = uncleanedEndpoints(status);
    const endpoint = endpoints.join(' / ');
    const next = JSON.stringify([orphans, warning, endpoint]);
    if (signature === next) return;
    signature = next;
    root.hidden = !warning;
    root.replaceChildren();
    if (root.hidden) return;
    const banner = el('aside', { class: 'orphan-banner', 'aria-label': '孤儿实例警报' });
    const list = el('div', { class: 'orphan-list' });
    const active = el('div', { class: 'orphan-title', role: 'alert' }, icon('warning'),
      el('strong', {}, orphans.length ? '发现孤儿实例' : '运行时清理尚未确认'),
      el('span', {}, '实例可能仍在消耗 CU，启动已锁定。'));
    banner.append(el('div', { class: 'shell orphan-inner' }, active, list));
    root.append(banner);
    if (!orphans.length || endpoints.length) list.append(el('div', { class: 'orphan-row' },
      endpoint && el('span', {}, '待确认 endpoint ', el('span', { class: 'num' }, endpoint)),
      button('重新扫描', event => withButton(event, async () => {
        await api('/orphans?refresh=1');
        await refreshStatus();
      }), { kind: 'btn-small btn-quiet', glyph: 'refresh' })));

    for (const instance of orphans) {
      const path = '/orphans/' + encodeURIComponent(instance.endpoint);
      const managed = instance.classification === 'recoverable_managed';
      const operation = managed ? '接管' : '探测';
      const inspect = button(operation, () => {
        confirmAction({
          title: operation + '实例', label: operation, danger: false,
          message: el('p', {}, managed ? '将此运行时接入控制台。' : '读取实例元数据以核对归属。', ' Endpoint ',
            el('code', { class: 'num' }, instance.endpoint)),
          action: async () => {
            const result = managed ? await adoptOrphan(instance.endpoint, instance.slot) : await post(path + '/probe');
            if (managed) toast('接管请求已提交。');
            else toast(result.classification === 'recoverable_managed' ? '已识别为可接管实例。' : '此实例的归属仍未知。');
            await refreshStatus();
          },
        });
      }, { kind: 'btn-small btn-quiet' });
      const destroy = button('销毁', () => {
        confirmAction({
          title: '销毁孤儿实例', label: '确认销毁',
          message: el('p', {}, '将释放 endpoint ', el('code', { class: 'num' }, instance.endpoint),
            '。此操作不可撤销，实例中的任务和未同步文件将丢失。'),
          action: async () => {
            await post(path + '/destroy');
            toast('孤儿实例已销毁。');
            await refreshStatus();
          },
        });
      }, { kind: 'btn-small btn-danger', glyph: 'trash' });
      list.append(el('div', { class: 'orphan-row' },
        el('span', {}, managed ? '可接管' : '外部实例 · 归属未知', ' · ',
          el('span', { class: 'num' }, [instance.gpu, instance.name, instance.endpoint].filter(Boolean).join(' / '))),
        el('div', { class: 'actions' }, inspect, destroy)));
    }
  };
}
