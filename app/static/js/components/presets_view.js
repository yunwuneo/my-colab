import { api, post } from '../api.js';
import { confirmAction, dialog } from '../utils/a11y.js';
import { button, duration, el, field, gib, heading, icon, selectControl } from '../utils/format.js';
import { cleanFilename, parseDownloadUrl, validGgufPath } from '../utils/url_parser.js';
import { toast } from './toast.js';

const EMPTY = {
  id: '', name: '', description: '', driver: 'comfyui', gpu_candidates: ['T4'], high_mem: false,
  idle_seconds: null, ttl_seconds: null, requires_tokens: [], custom_nodes: [], models: [], extra_comfy_args: [],
};
const GPUS = new Set(['T4', 'L4', 'G4', 'A100', 'H100', 'CPU']);
const TOKENS = ['HF_TOKEN', 'CIVITAI_TOKEN'];
const DRIVER_NAMES = { comfyui: '生图 · ComfyUI', llama_cpp: '文本 · llama.cpp' };
const DEFAULT_TEXT = { gpu: 'T4, L4, A100, G4, H100', idle: 480, ttl: 7200 };
const SHARD = /^(.+)-(\d{5})-of-(\d{5})\.gguf$/i;
const SAMPLING = [
  ['temperature', 'Temperature', 0, 2, 'any'],
  ['top_p', 'Top-P', 0, 1, 'any'],
  ['repeat_penalty', 'Repeat Penalty', 0.5, 2, 'any'],
  ['max_tokens', 'Max Tokens', 1, 131072, 1],
];

function input(type, value, attributes = {}) {
  return el('input', { type, value: value ?? '', ...attributes });
}

function itemGroup(name, addLabel, source, limit, build, notify) {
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
      notify?.();
      add.focus();
    }, { glyph: 'trash', kind: 'btn-small btn-stop' });
    records.set(item.root, item.read);
    item.root.append(el('div', { class: 'actions' }, remove));
    list.append(item.root);
    add.disabled = records.size >= limit;
    notify?.();
    return item.root;
  }
  for (const record of source) addItem(record);
  add.addEventListener('click', () => list.lastElementChild?.querySelector('input')?.focus());
  return {
    root: el('fieldset', { class: 'editor-group stack' }, el('legend', {}, name), list, el('div', {}, add)),
    read: () => [...records.values()].map(read => read()),
  };
}

function modelFields(model, gguf = false, notify = null) {
  const url = input('url', model.url, { required: true, maxlength: 4096, placeholder: 'https://…' });
  const path = input('text', model.path, { required: true, maxlength: 512, placeholder: gguf ? 'gguf/model.gguf' : 'checkpoints/model.safetensors' });
  let blobNotice = null;
  let pathError = null;
  if (gguf) {
    let suggested = '';
    let replacement = '';
    const fixButton = button('替换为 /resolve/', () => {
      if (!replacement) return;
      url.value = replacement;
      suggest();
      url.focus();
    }, { kind: 'btn-small' });
    blobNotice = el('div', { class: 'dl-notice', hidden: true },
      el('p', {}, '检测到 HuggingFace /blob/ 网页链接，下载需使用 /resolve/ 直链。'), fixButton);
    pathError = el('p', { class: 'form-message', hidden: true });
    function validateUrl(parsed) {
      const raw = url.value.trim();
      if (raw && parsed.fix === 'resolve' && parsed.replacement) {
        replacement = parsed.replacement;
        blobNotice.hidden = false;
        url.setCustomValidity('请将 HuggingFace /blob/ 链接替换为 /resolve/ 直链。');
      } else {
        replacement = '';
        blobNotice.hidden = true;
        url.setCustomValidity(raw && parsed.error === 'url_secret_query_forbidden'
          ? '链接包含敏感查询参数，请改用原始直链。' : '');
      }
    }
    function validatePath() {
      const value = path.value.trim();
      const message = value && !validGgufPath(value)
        ? '路径需为 gguf/ 下的 .gguf 文件（最多 3 层子路径，禁止 ..、隐藏文件、非法字符或末尾空格/句点）。' : '';
      path.setCustomValidity(message);
      pathError.textContent = message;
      pathError.hidden = !message;
    }
    function suggest() {
      const parsed = parseDownloadUrl(url.value.trim());
      validateUrl(parsed);
      if (!path.value || path.value === suggested) {
        const filename = parsed.filename ?? (parsed.replacement && parseDownloadUrl(parsed.replacement).filename);
        if (filename) {
          suggested = 'gguf/' + (/\.gguf$/i.test(filename) ? filename : cleanFilename(filename.slice(0, 195)) + '.gguf');
          path.value = suggested;
        } else if (path.value === suggested) {
          path.value = suggested = '';
        }
      }
      validatePath();
      notify?.();
    }
    url.addEventListener('input', suggest);
    url.addEventListener('blur', suggest);
    path.addEventListener('input', () => { validatePath(); notify?.(); });
    validateUrl(parseDownloadUrl(url.value.trim()));
    validatePath();
  }
  const sha = input('text', model.sha256, { pattern: '[0-9a-fA-F]{64}', maxlength: 64 });
  const size = input('number', model.size_bytes, { min: 1, max: 2 ** 50, step: 1 });
  return {
    root: el('div', { class: 'editor-item' }, field('下载 URL', url), blobNotice,
      field('模型相对路径', path), pathError,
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

function lines(value) { return value.split(/\r?\n/).map(line => line.trim()).filter(Boolean); }
function readNumber(control) { return control.value ? Number(control.value) : null; }

function llamaFields(data) {
  const source = data.llama ?? {};
  const primary = el('select', { 'aria-label': '主模型文件' });
  const primaryField = field('主模型文件', primary, '多文件非分片 GGUF 预设需指定 llama-server 加载的主模型；分片模型可自动识别 00001 分片。');
  let selectedPrimary = source.primary_model ?? '';
  let models;
  function syncPrimary() {
    if (!models) return;
    const files = models.read();
    const paths = [...new Set(files.map(item => item.path).filter(Boolean))];
    const show = files.length >= 2;
    primaryField.hidden = !show;
    primary.disabled = !show;
    if (!show) {
      primary.required = false;
      primary.setCustomValidity('');
      return;
    }
    const allShards = paths.length === files.length && paths.every(item => SHARD.test(item.split('/').at(-1) ?? ''));
    const options = [
      ['', allShards ? '自动（优先 00001 分片）' : '请选择主模型文件'],
      ...paths.map(item => [item, item]),
    ];
    primary.replaceChildren(...options.map(([value, label]) => el('option', { value }, label)));
    if (selectedPrimary && paths.includes(selectedPrimary)) {
      primary.value = selectedPrimary;
    } else if (!allShards && paths.length) {
      primary.value = selectedPrimary = paths[0];
    } else {
      primary.value = '';
      if (selectedPrimary && !paths.includes(selectedPrimary)) selectedPrimary = '';
    }
    primary.required = !allShards;
    primary.setCustomValidity(!allShards && !primary.value ? '多文件非分片 GGUF 预设必须指定主模型。' : '');
  }
  primary.addEventListener('change', () => {
    selectedPrimary = primary.value;
    primary.setCustomValidity(primary.required && !primary.value ? '多文件非分片 GGUF 预设必须指定主模型。' : '');
  });
  models = itemGroup('GGUF 模型', '添加模型', data.models ?? [], 32, model => modelFields(model, true, syncPrimary), syncPrimary);
  syncPrimary();
  const context = input('number', source.ctx_size ?? 16384, { min: 512, max: 131072, step: 1, required: true });
  const choices = [8192, 16384, 32768, 65536].map(value => {
    const control = button(value / 1024 + 'K', () => { context.value = value; markContext(); }, { kind: 'btn-small segmented-tab num' });
    return [value, control];
  });
  function markContext() {
    for (const [value, control] of choices) control.setAttribute('aria-pressed', String(Number(context.value) === value));
  }
  context.addEventListener('input', markContext);
  markContext();
  const types = ['q8_0', 'f16', 'bf16', 'q4_0'];
  const mixed = source.cache_type_k !== source.cache_type_v;
  const kv = selectControl([...types.map(value => [value, value]),
    ...(mixed ? [['mixed', 'K ' + source.cache_type_k + ' / V ' + source.cache_type_v]] : [])], 'KV 缓存类型',
    mixed ? 'mixed' : source.cache_type_k ?? 'q8_0');
  const reasoning = selectControl(['deepseek', 'deepseek-legacy', 'auto', 'none'].map(value => [value, value]),
    '思考格式', source.reasoning_format ?? 'deepseek');
  const think = selectControl([['', '模型默认'], ['1', '启用'], ['0', '关闭']], '思考模式',
    source.enable_thinking == null ? '' : String(Number(source.enable_thinking)));
  const prompt = el('textarea', { maxlength: 32768, rows: 4 }, source.system_prompt ?? '');
  const args = el('textarea', { rows: 3, spellcheck: 'false', placeholder: '--no-mmap' }, (source.extra_llama_args ?? []).join('\n'));
  const sampling = SAMPLING.map(([name, label, min, max, step]) =>
    [name, label, input('number', source.default_sampling?.[name], { min, max, step })]);
  const topP = sampling.find(([name]) => name === 'top_p')[2];
  return {
    root: el('fieldset', { class: 'editor-group stack' }, el('legend', {}, 'llama.cpp'), models.root, primaryField,
      field('上下文长度', context), el('div', { class: 'ctx-chips' }, choices.map(([, control]) => control)),
      el('div', { class: 'form-grid' }, field('K / V 缓存类型', kv), field('思考格式', reasoning), field('思考模式', think)),
      field('System Prompt', prompt), el('div', { class: 'form-grid' }, sampling.map(([, label, control]) => field(label, control))),
      field('额外 llama.cpp 参数', args, '每行一个参数。服务端校验允许的参数。')),
    read() {
      const files = models.read();
      if (!files.length) throw new Error('请至少添加一个 GGUF 模型。');
      if (files.some(model => parseDownloadUrl(model.url).fix === 'resolve')) {
        throw new Error('请先将 HuggingFace /blob/ 链接替换为 /resolve/ 直链。');
      }
      if (files.some(model => !validGgufPath(model.path))) {
        throw new Error('存在无效的 GGUF 模型路径，请修正后再保存。');
      }
      const allShards = files.every(model => SHARD.test(model.path.split('/').at(-1) ?? ''));
      const primaryModel = files.length >= 2
        ? (primary.value && files.some(model => model.path === primary.value) ? primary.value : null)
        : (files.some(model => model.path === source.primary_model) ? source.primary_model : null);
      if (files.length >= 2 && !allShards && !primaryModel) {
        throw new Error('多文件非分片 GGUF 预设必须选择主模型文件。');
      }
      if (topP.value && Number(topP.value) <= 0) throw new Error('Top-P 必须大于 0。');
      return { models: files, llama: {
        ...source,
        primary_model: primaryModel,
        ctx_size: Number(context.value), cache_type_k: kv.value === 'mixed' ? source.cache_type_k : kv.value,
        cache_type_v: kv.value === 'mixed' ? source.cache_type_v : kv.value, reasoning_format: reasoning.value,
        enable_thinking: think.value === '' ? null : think.value === '1', system_prompt: prompt.value,
        default_sampling: { ...source.default_sampling,
          ...Object.fromEntries(sampling.map(([name, , control]) => [name, readNumber(control)])) },
        extra_llama_args: lines(args.value),
      } };
    },
  };
}

function editPreset(preset, mode, onSave, suggestedDriver) {
  const edit = mode === 'edit';
  const data = preset ?? EMPTY;
  let driver = preset?.driver ?? (suggestedDriver || 'comfyui');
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
  const image = data.driver !== 'llama_cpp' ? data : EMPTY;
  const models = itemGroup('模型下载', '添加模型', image.models, 80, model => modelFields(model));
  const llama = llamaFields(data.driver === 'llama_cpp' ? data : {});
  const choices = Object.entries(DRIVER_NAMES).map(([value, label]) => {
    const control = input('radio', value, { name: 'driver', disabled: edit });
    control.addEventListener('change', () => {
      saveCommon();
      driver = value;
      syncDriver();
    });
    return el('label', { class: 'check-row' }, control, label);
  });
  const common = {
    comfyui: { gpu: 'T4', idle: '', ttl: '' },
    llama_cpp: DEFAULT_TEXT,
    ...(preset ? { [preset.driver ?? 'comfyui']: { gpu: data.gpu_candidates.join(', '),
      idle: data.idle_seconds ?? '', ttl: data.ttl_seconds ?? '' } } : {}),
  };
  function saveCommon() {
    common[driver] = { gpu: gpu.value, idle: idle.value, ttl: ttl.value };
  }
  function syncDriver() {
    const text = driver === 'llama_cpp';
    comfy.hidden = comfy.disabled = text;
    llama.root.hidden = llama.root.disabled = !text;
    for (const label of choices) label.firstElementChild.checked = label.firstElementChild.value === driver;
    const values = common[driver];
    gpu.value = values.gpu;
    idle.value = values.idle;
    ttl.value = values.ttl;
  }
  const nodes = itemGroup('自定义节点', '添加节点', data.custom_nodes, 32, nodeFields);
  const args = el('textarea', { rows: 3, spellcheck: 'false', placeholder: '--lowvram' }, data.extra_comfy_args.join('\n'));
  const comfy = el('fieldset', { class: 'editor-group stack' }, el('legend', {}, 'ComfyUI'),
    models.root, nodes.root, field('额外 ComfyUI 参数', args, '每行一个参数。服务端校验允许的参数。'));
  syncDriver();
  const message = el('p', { class: 'form-message', role: 'alert', hidden: true });
  const submit = el('button', { class: 'btn btn-primary', type: 'submit' }, '保存预设');
  const form = el('form', { class: 'stack' },
    el('div', { class: 'form-grid' }, field('预设 ID', id, '小写字母、数字与连字符'), field('名称', name)),
    field('描述', description),
    el('fieldset', { class: 'editor-group stack driver-switch' }, el('legend', {}, '驱动'),
      el('div', { class: 'actions' }, choices)),
    field('GPU 候选顺序', gpu, '以逗号分隔。支持 T4、L4、G4、A100、H100、CPU。'),
    el('label', { class: 'check-row' }, high, 'High-RAM'),
    el('div', { class: 'form-grid' }, field('空闲停止时间（秒）', idle, '留空使用控制面默认值'), field('硬 TTL（秒）', ttl, '留空使用控制面默认值')),
    el('fieldset', { class: 'editor-group stack' }, el('legend', {}, '下载所需令牌'),
      el('div', { class: 'actions' }, tokens.map(token => el('label', { class: 'check-row num' }, token, token.value)))),
    comfy, llama.root,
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
        id: id.value.trim(), name: name.value.trim(), description: description.value.trim(), driver,
        gpu_candidates: candidates, high_mem: high.checked,
        idle_seconds: idle.value ? Number(idle.value) : null, ttl_seconds: ttl.value ? Number(ttl.value) : null,
        requires_tokens: tokens.filter(token => token.checked).map(token => token.value),
        ...(driver === 'llama_cpp' ? llama.read() :
          { models: models.read(), custom_nodes: nodes.read(), extra_comfy_args: lines(args.value) }),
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
  let driver = '';
  const add = button('新建预设', () => editPreset(null, 'new', onSave, driver), { glyph: 'plus', kind: 'btn-primary' });
  const filters = el('div', { class: 'segmented-tabs preset-filters', role: 'group', 'aria-label': '预设驱动筛选' });
  const root = el('div', {}, heading('启动预设', '管理模型、节点与启动参数。', add), filters, content);
  let last;
  for (const [value, label] of [['', '全部'], ...Object.entries(DRIVER_NAMES)]) {
    const control = button(label, () => {
      driver = value;
      for (const tab of filters.children) tab.setAttribute('aria-pressed', String(tab === control));
      draw(last);
    }, { kind: 'segmented-tab' });
    control.setAttribute('aria-pressed', String(!value));
    if (value) control.dataset.driver = value;
    filters.append(control);
  }

  function draw(presets) {
      if (!presets) {
        content.replaceChildren(el('div', { class: 'skeleton loading-panel', role: 'status' }, el('span', { class: 'sr-only' }, '正在加载预设')));
        return;
      }
      presets = presets.filter(preset => !driver || preset.driver === driver);
      if (!presets.length) {
        content.replaceChildren(el('div', { class: 'empty card' }, icon('layers'), el('p', {}, '暂无预设')));
        return;
      }
      content.replaceChildren(...presets.map(preset => {
        const text = preset.driver === 'llama_cpp';
        const controls = el('div', { class: 'actions' },
          button('复制', () => editPreset(preset, 'copy', onSave), { glyph: 'copy', kind: 'btn-small' }));
        if (!preset.builtin) controls.append(
          button('编辑', () => editPreset(preset, 'edit', onSave), { kind: 'btn-small' }),
          button('删除', () => confirmAction({
            title: '删除自定义预设', label: '确认删除',
            message: el('p', {}, '将删除预设 ', el('strong', {}, preset.name),
              text ? '。对话历史保存在本地数据库中，不会随之删除。' : '。已同步的出图仍可在画廊查看。'),
            action: async () => {
              await api('/presets/' + encodeURIComponent(preset.id), { method: 'DELETE' });
              onDelete(preset.id);
              toast('预设已删除。');
            },
          }), { glyph: 'trash', kind: 'btn-small btn-stop' }));
        const bytes = preset.models.reduce((size, model) => size + (model.size_bytes ?? 0), 0);
        return el('article', { class: 'card section-card preset-row' },
          el('div', { class: 'stack' }, el('div', { class: 'preset-meta' }, el('h2', {}, preset.name),
            el('span', { class: 'pill pill-driver', 'data-driver': preset.driver }, DRIVER_NAMES[preset.driver ?? 'comfyui']),
            el('span', { class: 'pill' }, preset.builtin ? '内置 · 只读' : '自定义')),
          preset.description && el('p', { class: 'muted' }, preset.description),
          el('div', { class: 'preset-meta dim num' }, el('span', {}, preset.gpu_candidates.join(' → ')),
            el('span', {}, preset.models.length + ' 个模型'), text ? el('span', {}, '上下文 ' + preset.llama.ctx_size + ' · KV ' + preset.llama.cache_type_k + '/' + preset.llama.cache_type_v) :
              el('span', {}, preset.custom_nodes.length + ' 个节点'),
            text && el('span', {}, '思考 ' + preset.llama.reasoning_format),
            bytes ? el('span', {}, (preset.models.some(model => model.size_bytes == null) ? '≥ ' : '') + gib(bytes)) :
              text && el('span', {}, '模型大小未知'),
            preset.idle_seconds ? el('span', {}, '空闲 ' + duration(preset.idle_seconds)) : null)),
          controls);
      }));
  }

  return { root, render(presets) {
    if (last === presets && content.childElementCount) return;
    last = presets;
    draw(presets);
  } };
}
