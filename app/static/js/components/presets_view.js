import { api, post } from '../api.js';
import { confirmAction, dialog } from '../utils/a11y.js';
import { button, duration, el, field, gib, heading, icon } from '../utils/format.js';
import { toast } from './toast.js';

const EMPTY = {
  id: '', name: '', description: '', driver: 'comfyui', gpu_candidates: ['T4'], high_mem: false,
  idle_seconds: null, ttl_seconds: null, requires_tokens: [], custom_nodes: [], models: [], extra_comfy_args: [],
};
const GPUS = new Set(['T4', 'L4', 'G4', 'A100', 'H100', 'CPU']);
const TOKENS = ['HF_TOKEN', 'CIVITAI_TOKEN'];

function input(type, value, attributes = {}) {
  return el('input', { type, value: value ?? '', ...attributes });
}

function itemGroup(name, addLabel, source, limit, build) {
  const list = el('div');
  const records = new Map();
  const add = button(addLabel, () => addItem(), { glyph: 'plus', kind: 'btn-small' });
  function addItem(value = {}) {
    if (records.size >= limit) return;
    const item = build(value);
    const remove = button('移除此项', () => {
      records.delete(item.root);
      item.root.remove();
      add.disabled = false;
      add.focus();
    }, { glyph: 'trash', kind: 'btn-small btn-stop' });
    records.set(item.root, item.read);
    item.root.append(el('div', { class: 'actions' }, remove));
    list.append(item.root);
    add.disabled = records.size >= limit;
    return item.root;
  }
  for (const record of source) addItem(record);
  add.addEventListener('click', () => list.lastElementChild?.querySelector('input')?.focus());
  return {
    root: el('fieldset', { class: 'editor-group stack' }, el('legend', {}, name), list, el('div', {}, add)),
    read: () => [...records.values()].map(read => read()),
  };
}

function modelFields(model) {
  const url = input('url', model.url, { required: true, maxlength: 4096, placeholder: 'https://…' });
  const path = input('text', model.path, { required: true, maxlength: 512, placeholder: 'checkpoints/model.safetensors' });
  const sha = input('text', model.sha256, { pattern: '[0-9a-fA-F]{64}', maxlength: 64 });
  const size = input('number', model.size_bytes, { min: 1, max: 2 ** 50, step: 1 });
  return {
    root: el('div', { class: 'editor-item' }, field('下载 URL', url), field('模型相对路径', path),
      el('div', { class: 'form-grid' }, field('SHA-256（选填）', sha), field('字节数（选填）', size))),
    read: () => ({ url: url.value.trim(), path: path.value.trim(), sha256: sha.value.trim() || null, size_bytes: size.value ? Number(size.value) : null }),
  };
}

function nodeFields(node) {
  const url = input('url', node.repo, { required: true, maxlength: 256, placeholder: 'https://github.com/owner/repo' });
  const ref = input('text', node.ref, { maxlength: 128, placeholder: 'main' });
  return {
    root: el('div', { class: 'editor-item' }, field('GitHub 仓库', url), field('Git ref（选填）', ref)),
    read: () => ({ repo: url.value.trim(), ref: ref.value.trim() || null }),
  };
}

function editPreset(preset, mode, onSave) {
  const edit = mode === 'edit';
  const data = preset ?? EMPTY;
  const panel = dialog(edit ? '编辑预设' : mode === 'copy' ? '复制预设' : '新建预设', 'drawer');
  const id = input('text', mode === 'copy' ? data.id.slice(0, 59).replace(/-+$/, '') + '-copy' : data.id, {
    required: true, pattern: '[a-z0-9][a-z0-9\\-]{0,63}', maxlength: 64, readonly: edit,
  });
  const name = input('text', mode === 'copy' ? data.name.slice(0, 96) + ' 副本' : data.name, { required: true, maxlength: 100 });
  const description = el('textarea', { maxlength: 1000, rows: 3 }, data.description);
  const gpu = input('text', data.gpu_candidates.join(', '), { required: true });
  const high = el('input', { type: 'checkbox', checked: data.high_mem });
  const idle = input('number', data.idle_seconds, { min: 1, max: 86400, step: 1 });
  const ttl = input('number', data.ttl_seconds, { min: 1, max: 86400, step: 1 });
  const tokens = TOKENS.map(token => el('input', { type: 'checkbox', value: token, checked: data.requires_tokens.includes(token) }));
  const models = itemGroup('模型下载', '添加模型', data.models, 80, modelFields);
  const nodes = itemGroup('自定义节点', '添加节点', data.custom_nodes, 32, nodeFields);
  const args = el('textarea', { rows: 3, spellcheck: 'false', placeholder: '--lowvram' }, data.extra_comfy_args.join('\n'));
  const message = el('p', { class: 'form-message', role: 'alert', hidden: true });
  const submit = el('button', { class: 'btn btn-primary', type: 'submit' }, '保存预设');
  const form = el('form', { class: 'stack' },
    el('div', { class: 'form-grid' }, field('预设 ID', id, '小写字母、数字与连字符'), field('名称', name)),
    field('描述', description),
    field('GPU 候选顺序', gpu, '以逗号分隔。支持 T4、L4、G4、A100、H100、CPU。'),
    el('label', { class: 'check-row' }, high, 'High-RAM'),
    el('div', { class: 'form-grid' }, field('空闲停止时间（秒）', idle, '留空使用控制面默认值'), field('硬 TTL（秒）', ttl, '留空使用控制面默认值')),
    el('fieldset', { class: 'editor-group stack' }, el('legend', {}, '下载所需令牌'),
      el('div', { class: 'actions' }, tokens.map(token => el('label', { class: 'check-row num' }, token, token.value)))),
    models.root, nodes.root, field('额外 ComfyUI 参数', args, '每行一个参数。服务端校验允许的参数。'),
    message, el('div', { class: 'dialog-actions' }, button('取消', panel.close), submit));
  panel.body.append(form);
  form.addEventListener('submit', async event => {
    event.preventDefault();
    submit.disabled = true;
    message.hidden = true;
    try {
      const candidates = gpu.value.split(/[\s,，]+/).filter(Boolean).map(value => value.toUpperCase());
      if (!candidates.length || candidates.some(value => !GPUS.has(value)) || new Set(candidates).size !== candidates.length) {
        throw new Error('请使用不重复的有效 GPU 候选项。');
      }
      const payload = {
        id: id.value.trim(), name: name.value.trim(), description: description.value.trim(), driver: 'comfyui',
        gpu_candidates: candidates, high_mem: high.checked,
        idle_seconds: idle.value ? Number(idle.value) : null, ttl_seconds: ttl.value ? Number(ttl.value) : null,
        requires_tokens: tokens.filter(token => token.checked).map(token => token.value),
        models: models.read(), custom_nodes: nodes.read(),
        extra_comfy_args: args.value.split(/\r?\n/).map(value => value.trim()).filter(Boolean),
      };
      const saved = edit ? await api('/presets/' + encodeURIComponent(data.id), { method: 'PUT', data: payload })
        : await post('/presets', payload);
      panel.close();
      onSave(saved);
      toast('预设已保存。');
    } catch (error) {
      message.textContent = error.message;
      message.hidden = false;
    } finally {
      submit.disabled = false;
    }
  });
  panel.open(edit ? name : id);
}

export function presetsView({ onSave, onDelete }) {
  const content = el('div', { class: 'stack' });
  const add = button('新建预设', () => editPreset(null, 'new', onSave), { glyph: 'plus', kind: 'btn-primary' });
  const root = el('div', {}, heading('启动预设', '管理模型、节点与启动参数。', add), content);
  let last;

  return {
    root,
    render(presets) {
      if (last === presets) return;
      last = presets;
      if (!presets) {
        content.replaceChildren(el('div', { class: 'skeleton loading-panel', role: 'status' }, el('span', { class: 'sr-only' }, '正在加载预设')));
        return;
      }
      if (!presets.length) {
        content.replaceChildren(el('div', { class: 'empty card' }, icon('layers'), el('p', {}, '暂无预设')));
        return;
      }
      content.replaceChildren(...presets.map(preset => {
        const controls = el('div', { class: 'actions' },
          button('复制', () => editPreset(preset, 'copy', onSave), { glyph: 'copy', kind: 'btn-small' }));
        if (!preset.builtin) controls.append(
          button('编辑', () => editPreset(preset, 'edit', onSave), { kind: 'btn-small' }),
          button('删除', () => confirmAction({
            title: '删除自定义预设', label: '确认删除',
            message: el('p', {}, '将删除预设 ', el('strong', {}, preset.name), '。已同步的出图仍可在画廊查看。'),
            action: async () => {
              await api('/presets/' + encodeURIComponent(preset.id), { method: 'DELETE' });
              onDelete(preset.id);
              toast('预设已删除。');
            },
          }), { glyph: 'trash', kind: 'btn-small btn-stop' }));
        const bytes = preset.models.reduce((size, model) => size + (model.size_bytes ?? 0), 0);
        return el('article', { class: 'card section-card preset-row' },
          el('div', { class: 'stack' }, el('div', { class: 'preset-meta' }, el('h2', {}, preset.name),
            el('span', { class: 'pill' }, preset.builtin ? '内置 · 只读' : '自定义')),
          preset.description && el('p', { class: 'muted' }, preset.description),
          el('div', { class: 'preset-meta dim num' }, el('span', {}, preset.gpu_candidates.join(' → ')),
            el('span', {}, preset.models.length + ' 个模型'), el('span', {}, preset.custom_nodes.length + ' 个节点'),
            bytes ? el('span', {}, gib(bytes)) : null,
            preset.idle_seconds ? el('span', {}, '空闲 ' + duration(preset.idle_seconds)) : null)),
          controls);
      }));
    },
  };
}
