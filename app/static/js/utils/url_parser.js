export const DOMAINS = [
  'huggingface.co', 'hf.co', 'civitai.com', 'github.com', 'raw.githubusercontent.com',
  'objects.githubusercontent.com', 'release-assets.githubusercontent.com',
];

export const DIRECTORY_GROUPS = [
  ['基础与生成', [
    ['checkpoints', '整合模型'], ['diffusion_models', '扩散模型'], ['unet', 'UNet'],
    ['loras', 'LoRA'], ['vae', 'VAE'], ['vae_approx', '近似 VAE'], ['model_patches', '模型补丁'],
  ]],
  ['编码与条件控制', [
    ['clip', 'CLIP'], ['clip_vision', '视觉 CLIP'], ['text_encoders', '文本编码器'],
    ['audio_encoders', '音频编码器'], ['controlnet', 'ControlNet'], ['ipadapter', 'IP-Adapter'],
    ['gligen', 'GLIGEN'],
  ]],
  ['扩展与配置', [
    ['embeddings', '嵌入模型'], ['upscale_models', '像素放大模型'], ['latent_upscale_models', '潜空间放大模型'],
    ['style_models', '风格模型'], ['hypernetworks', '超网络'], ['configs', '配置文件'],
  ]],
];
export const SUBDIRS = new Set(DIRECTORY_GROUPS.flatMap(([, options]) => options.map(([value]) => value)));

const SECRET_QUERY_KEYS = new Set([
  'token', 'access_token', 'refresh_token', 'api_key', 'apikey', 'key', 'secret',
  'password', 'auth', 'authorization', 'sig', 'signature', 'jwt', 'code', 'x-amz-signature',
  'x-amz-credential', 'x-amz-security-token', 'x-goog-signature', 'x-goog-credential', 'colab-runtime-proxy-token',
]);
const TOKEN_VALUE = /hf_[a-z0-9_-]{8,}/i;
const PART = /^[\p{L}\p{N}_][\p{L}\p{N}_ .()+-]{0,199}(?![\s\S])/u;
const INVALID_URL_CHAR = /[\p{White_Space}\u0000-\u0020\u007f-\u009f\\]/u;
const encoder = new TextEncoder();

function matchesDomain(host, domain) {
  return host === domain || host.endsWith('.' + domain);
}

function decoded(value) {
  try { return decodeURIComponent(value); } catch { return value; }
}

export function cleanFilename(value) {
  const clean = value.trim().replace(/[^\p{L}\p{N}_ .()+-]+/gu, '_').replace(/^[ .()+-]+/u, '');
  let result = '';
  for (const char of [...clean].slice(0, 200)) {
    if (encoder.encode(result + char).length > 249) break;
    result += char;
  }
  return result.replace(/[. ]+$/u, '');
}

export function inferSubdir(segments) {
  for (const segment of segments.slice(0, -1).reverse()) {
    const name = segment.toLowerCase();
    if (SUBDIRS.has(name)) return name;
  }
  const filename = segments.at(-1)?.toLowerCase() ?? '';
  if (/(?:^|[_.-])lora(?:[_.-]|$)/u.test(filename)) return 'loras';
  if (/(?:^|[_.-])vae(?:[_.-]|$)/u.test(filename)) return 'vae';
  if (filename.includes('controlnet')) return 'controlnet';
  if (filename.includes('ipadapter') || filename.includes('ip-adapter')) return 'ipadapter';
  if (filename.endsWith('.yaml') || filename.endsWith('.yml')) return 'configs';
  return null;
}

export function splitTargetPrefix(filename) {
  const slash = filename.indexOf('/');
  if (slash < 1 || slash === filename.length - 1) return null;
  const subdir = filename.slice(0, slash);
  return SUBDIRS.has(subdir) ? { subdir, filename: filename.slice(slash + 1) } : null;
}

export function validTargetPath(subdir, filename) {
  const path = subdir + '/' + filename;
  const parts = filename.split('/');
  return SUBDIRS.has(subdir) && [...path].length <= 512
    && parts.every(part => PART.test(part) && !/[. ]$/u.test(part) && encoder.encode(part).length <= 255)
    && encoder.encode('.' + parts.at(-1) + '.part').length <= 255;
}

export function validGgufPath(value) {
  if (typeof value !== 'string' || [...value].length > 512) return false;
  const parts = value.split('/');
  return parts.length >= 2 && parts.length <= 4
    && parts[0] === 'gguf'
    && parts.at(-1).toLowerCase().endsWith('.gguf')
    && parts.every(part => PART.test(part) && !/[. ]$/u.test(part) && encoder.encode(part).length <= 255)
    && encoder.encode('.' + parts.at(-1) + '.part').length <= 255;
}

export function parseDownloadUrl(value) {
  const invalid = { error: 'invalid_download_url' };
  if (!value || [...value].length > 4096 || INVALID_URL_CHAR.test(value)) return invalid;
  const authority = /^https:\/\/([a-z0-9.-]+)(?::(\d*))?(?=[/?#]|$)/i.exec(value);
  if (!authority || (authority[2] && Number(authority[2]) !== 443)) return invalid;
  const host = authority[1].toLowerCase();
  const domain = DOMAINS.find(item => matchesDomain(host, item));
  if (!domain) return invalid;
  let url;
  try { url = new URL(value); } catch { return invalid; }
  for (const [key, field] of url.searchParams) {
    if (SECRET_QUERY_KEYS.has(key.trim().toLowerCase()) || TOKEN_VALUE.test(field)) {
      return { error: 'url_secret_query_forbidden' };
    }
  }
  if (value.includes('#')) return { ...invalid, fix: 'fragment', replacement: value.split('#', 1)[0] };
  const token = domain === 'huggingface.co' || host === 'hf.co' ? 'HF_TOKEN'
    : domain === 'civitai.com' ? 'CIVITAI_TOKEN' : null;
  const source = { host, domain, token };
  const blob = /^\/(?:datasets\/|spaces\/)?[^/]+\/[^/]+\/blob\//u;
  if ((domain === 'huggingface.co' || domain === 'hf.co') && blob.test(url.pathname)) {
    url.pathname = url.pathname.replace(blob, match => match.replace(/blob\/$/u, 'resolve/'));
    return { ...source, ...invalid, fix: 'resolve', replacement: url.href };
  }
  if (domain === 'civitai.com' && /^\/models\/\d+(?:\/|$)/i.test(url.pathname)) {
    return { ...source, ...invalid, fix: 'civitai-page' };
  }
  const segments = url.pathname.split('/').filter(Boolean).map(decoded);
  const manualFilename = domain === 'civitai.com' && /^\/api\/download\/models\/\d+\/?$/i.test(url.pathname);
  return {
    ...source, manualFilename,
    filename: manualFilename || url.pathname.endsWith('/') ? '' : cleanFilename(segments.at(-1) ?? ''),
    subdir: inferSubdir(segments),
  };
}
