import { button, el } from './format.js';

const PROTOCOLS = new Set(['http:', 'https:', 'mailto:']);
const ESCAPABLE = /[!"#$%&'()*+,\-./:;<=>?@[\]\\^_`{|}~]/;
const INLINE = /\\|<|!\[|\[|`+|\*\*\*|___|\*\*|__|~~|\*|_/g;
const FENCE = /^ {0,3}(`{3,}|~{3,})([^\n]*)$/;
const HEADING = /^ {0,3}(#{1,6})[ \t]+(.+)$/;
const SPACE = /\s/;
const RULE = /^ {0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$/;
const QUOTE = /^ {0,3}> ?/;
const LIST = /^ {0,3}([-+*]|\d{1,9}[.)])\s+(.*)$/;
const escapeText = value => value.replace(/\\([!"#$%&'()*+,\-./:;<=>?@[\]\\^_`{|}~])/g, '$1');

function safeLink(value) {
  if (/[\u0000-\u001f\u007f]/.test(value)) return null;
  try {
    const url = new URL(escapeText(value));
    return PROTOCOLS.has(url.protocol) ? url.href : null;
  } catch { return null; }
}

function matchFence(line) {
  const match = line.match(FENCE);
  if (!match) return null;
  if (match[1][0] === '`' && match[2].includes('`')) return null;
  return match;
}

function stripHeadingClose(text) {
  let end = text.length;
  while (end > 0 && (text[end - 1] === ' ' || text[end - 1] === '\t')) end--;
  const hashEnd = end;
  while (end > 0 && text[end - 1] === '#') end--;
  if (end < hashEnd && (end === 0 || text[end - 1] === ' ' || text[end - 1] === '\t')) {
    while (end > 0 && (text[end - 1] === ' ' || text[end - 1] === '\t')) end--;
    return text.slice(0, end);
  }
  return text.slice(0, hashEnd);
}

function htmlTag(source, start) {
  let index = start + 1;
  if (source[index] === '/') index++;
  const first = source[index];
  if (!first || !((first >= 'A' && first <= 'Z') || (first >= 'a' && first <= 'z'))) return null;
  const limit = Math.min(start + 4096, source.length);
  for (index++; index < limit; index++) {
    const char = source[index];
    if (char === '>') return source.slice(start, index + 1);
    if (char === '<' || char === '\n') return null;
  }
  return null;
}

function linkLabel(source, start) {
  const limit = Math.min(start + 4096, source.length);
  for (let index = start; index < limit; index++) {
    const char = source[index];
    if (char === '\\') {
      if (source[index + 1] === '\n') return null;
      index++;
      continue;
    }
    if (char === '\n' || char === '[') return null;
    if (char === ']') return source[index + 1] === '(' ? { name: source.slice(start, index), next: index + 2 } : null;
  }
  return null;
}

function destination(source, start) {
  let depth = 1;
  const end = Math.min(start + 4096, source.length);
  for (let index = start; index < end; index++) {
    const char = source[index];
    if (char === '\\') { index++; continue; }
    if (char === '\n') return null;
    if (char === '(') depth++;
    if (char === ')' && --depth === 0) {
      const raw = source.slice(start, index).trim();
      const match = raw.match(/^(?:<([^<>]+)>|(\S+?))(?:\s+["'][^\n]*["'])?$/);
      return { end: index + 1, url: match ? match[1] ?? match[2] : '' };
    }
  }
  return null;
}

function closingCode(source, token, start, noClose) {
  const limit = Math.min(source.length, start + 4096);
  const scanFrom = Math.max(start, (noClose?.get(token) ?? -1) + 1);
  if (scanFrom > limit) return -1;
  for (let end = source.indexOf(token, scanFrom); end !== -1; end = source.indexOf(token, end + token.length)) {
    if (end > limit) {
      noClose?.set(token, end - 1);
      return -1;
    }
    if (source[end - 1] !== '`' && source[end + token.length] !== '`') return end;
  }
  noClose?.set(token, source.length);
  return -1;
}

function closingDelimiter(source, token, start, noClose) {
  if (!source[start] || SPACE.test(source[start])) return -1;
  const limit = Math.min(source.length, start + 4096);
  const scanFrom = Math.max(start + 1, (noClose?.get(token) ?? -1) + 1);
  if (scanFrom > limit) return -1;
  for (let end = source.indexOf(token, scanFrom); end !== -1; end = source.indexOf(token, end + 1)) {
    if (end > limit) {
      noClose?.set(token, end - 1);
      return -1;
    }
    const prev = source[end - 1];
    if (!SPACE.test(prev) && prev !== '\\') {
      if (end - 1 > (noClose?.get(token) ?? -1)) noClose?.set(token, end - 1);
      return end;
    }
  }
  noClose?.set(token, source.length);
  return -1;
}

function inline(source, depth = 0, links = true) {
  const result = document.createDocumentFragment();
  const addText = value => { if (value) result.append(document.createTextNode(value)); };
  if (depth >= 8) { addText(source); return result; }
  const markers = new RegExp(INLINE);
  const noClose = new Map();
  const noCloseCode = new Map();
  let offset = 0;
  for (let match; (match = markers.exec(source));) {
    const token = match[0];
    const start = match.index;
    let end = markers.lastIndex;
    addText(source.slice(offset, start));
    let node;
    if (token === '\\' && ESCAPABLE.test(source[end] ?? '')) {
      addText(source[end++]);
    } else if (token === '<') {
      const raw = htmlTag(source, start);
      addText(raw ?? token);
      if (raw) end = start + raw.length;
    } else if (token === '[' || token === '![') {
      const label = linkLabel(source, end);
      const target = label && destination(source, label.next);
      if (!target) addText(token);
      else {
        end = target.end;
        const name = label.name;
        const href = links ? safeLink(target.url) : null;
        if (token === '![') node = el('span', { class: 'md-image-label' }, '[图片: ' + escapeText(name) + ']');
        else if (href) {
          const external = !href.startsWith('mailto:');
          node = el('a', { href, target: external ? '_blank' : null, rel: 'noopener noreferrer nofollow' }, inline(name, depth + 1, false));
        } else addText(source.slice(start, end));
      }
    } else if (token[0] === '`') {
      const close = closingCode(source, token, end, noCloseCode);
      if (close < 0) addText(token);
      else {
        let value = source.slice(end, close).replace(/\n/g, ' ');
        if (value.startsWith(' ') && value.endsWith(' ') && /\S/.test(value)) value = value.slice(1, -1);
        node = el('code', {}, value);
        end = close + token.length;
      }
    } else {
      const emphasis = token[0] === '_';
      const open = source[end] && !SPACE.test(source[end]) && (!emphasis || !/[\p{L}\p{N}]/u.test(source[start - 1] ?? ''));
      const close = open ? closingDelimiter(source, token, end, noClose) : -1;
      if (close < 0) addText(token);
      else {
        const content = inline(source.slice(end, close), depth + 1, links);
        const tag = token === '~~' ? 'del' : token.length > 1 ? 'strong' : 'em';
        node = el(tag, {}, token.length === 3 ? el('em', {}, content) : content);
        end = close + token.length;
      }
    }
    if (node) result.append(node);
    offset = markers.lastIndex = end;
  }
  addText(source.slice(offset));
  return result;
}

function codeBlock(language, text) {
  let resetTimer;
  const copy = button('复制', async () => {
    clearTimeout(resetTimer);
    try {
      await navigator.clipboard.writeText(text);
      copy.textContent = '已复制';
    } catch { copy.textContent = '复制失败'; }
    resetTimer = setTimeout(() => { copy.textContent = '复制'; }, 1500);
  }, { kind: 'btn-small btn-quiet' });
  return el('div', { class: 'md-code' },
    el('div', { class: 'md-code-head' }, el('span', { class: 'num' }, language || '代码'), copy),
    el('pre', { tabindex: '0' }, el('code', {}, text)));
}

function cells(line) {
  const value = line.trim().replace(/^\|/, '').replace(/(?<!\\)\|$/, '');
  return value.split(/(?<!\\)\|/).map(cell => cell.trim());
}

function alignment(line) {
  if (!line?.includes('|')) return null;
  const delimiters = cells(line);
  if (!delimiters.every(item => /^:?-{3,}:?$/.test(item))) return null;
  return delimiters.map(item => item.endsWith(':') ? item.startsWith(':') ? 'center' : 'right' : 'left');
}

function separate(line) {
  return !line.trim() || Boolean(matchFence(line)) || HEADING.test(line) || RULE.test(line) || QUOTE.test(line) || LIST.test(line);
}

function blocks(value) {
  const lines = value.split('\n');
  const result = [];
  let start = 0;
  for (let index = 0; index < lines.length;) {
    const from = index;
    const line = lines[index++];
    const block = { start, boundary: start + line.length + 1 };
    const fence = matchFence(line);
    const title = line.match(HEADING);
    const list = line.match(LIST);
    const align = line.includes('|') ? alignment(lines[index]) : null;
    if (!line.trim()) {
      start += line.length + 1;
      continue;
    }
    if (fence) {
      const close = new RegExp('^ {0,3}' + fence[1][0] + '{' + fence[1].length + ',}[ \\t]*$');
      while (index < lines.length && !close.test(lines[index])) index++;
      block.type = 'code';
      block.text = lines.slice(from + 1, index).join('\n');
      block.language = fence[2].trim().split(/\s/)[0].slice(0, 64);
      if (index < lines.length) index++;
    } else if (title) {
      block.type = 'heading';
      block.level = title[1].length;
      block.text = stripHeadingClose(title[2]);
    } else if (RULE.test(line)) block.type = 'rule';
    else if (QUOTE.test(line)) {
      while (index < lines.length && QUOTE.test(lines[index])) index++;
      block.type = 'quote';
      block.text = lines.slice(from, index).map(item => item.replace(QUOTE, '')).join('\n');
    } else if (list) {
      block.type = 'list';
      const ordered = /^\d/.test(list[1]);
      block.ordered = ordered;
      block.number = ordered ? Number.parseInt(list[1], 10) : null;
      block.items = [list[2]];
      while (index < lines.length) {
        const item = lines[index].match(LIST);
        if (item && /^\d/.test(item[1]) === ordered) block.items.push(item[2]);
        else if (/^ {2,}\S/.test(lines[index])) block.items[block.items.length - 1] += '\n' + lines[index].trim();
        else break;
        index++;
      }
    } else if (align && align.length === cells(line).length) {
      block.type = 'table';
      block.align = align;
      block.head = cells(line);
      block.boundary += lines[index++].length + 1;
      block.rows = [];
      while (index < lines.length && lines[index].includes('|') && !separate(lines[index])) block.rows.push(cells(lines[index++]));
    } else {
      block.type = 'paragraph';
      while (index < lines.length && !separate(lines[index])) {
        const nextAlign = lines[index].includes('|') && alignment(lines[index + 1]);
        if (nextAlign && nextAlign.length === cells(lines[index]).length) break;
        index++;
      }
      block.text = lines.slice(from, index).join('\n');
    }
    for (let consumed = from; consumed < index; consumed++) start += lines[consumed].length + 1;
    block.end = start;
    result.push(block);
  }
  return result;
}

function nodeFor(block, depth = 0) {
  switch (block.type) {
    case 'code': return codeBlock(block.language, block.text);
    case 'heading': return el('h' + block.level, {}, inline(block.text));
    case 'rule': return el('hr');
    case 'quote': return el('blockquote', {}, depth >= 8 ? block.text : blocks(block.text).map(item => nodeFor(item, depth + 1)));
    case 'list': return el(block.ordered ? 'ol' : 'ul', { start: block.number }, block.items.map(item => el('li', {}, inline(item))));
    case 'table': {
      const row = (values, heading) => el('tr', {}, block.align.map((align, index) =>
        el(heading ? 'th' : 'td', { 'data-align': align, scope: heading ? 'col' : null }, inline(values[index] ?? ''))));
      return el('div', { class: 'md-table', tabindex: '0' }, el('table', {},
        el('thead', {}, row(block.head, true)), el('tbody', {}, block.rows.map(item => row(item, false)))));
    }
    default: return el('p', {}, inline(block.text));
  }
}

export function renderMarkdown(value) {
  return el('div', { class: 'md-prose' }, blocks(String(value ?? '').replace(/\r\n?/g, '\n')).map(item => nodeFor(item)));
}

export function incrementalMarkdown(root) {
  const sealed = el('div', { class: 'md-sealed' });
  const live = el('div', { class: 'md-live' });
  const caret = el('span', { class: 'stream-caret', 'aria-hidden': 'true', hidden: true });
  root.classList.add('md-prose');
  root.replaceChildren(sealed, live);
  let previous = '';
  let offset = 0;
  let pending;
  let frame = null;

  function flush() {
    frame = null;
    const { text, streaming, after } = pending;
    const value = text.replace(/\r\n?/g, '\n');
    if (!value.startsWith(previous) || offset > value.length) {
      sealed.replaceChildren();
      offset = 0;
    }
    previous = value;
    const remaining = value.slice(offset);
    const items = blocks(remaining);
    const last = items.at(-1);
    let stable = items.length;
    if (streaming && last) {
      stable--;
      // An unfinished opener or table separator can still merge with its preceding block.
      const prior = items.at(-2);
      if (prior && prior.end === last.start && last.boundary > remaining.length) stable--;
    }
    for (const item of items.slice(0, stable)) sealed.append(nodeFor(item));
    const unsettled = items.slice(stable);
    offset += unsettled[0]?.start ?? remaining.length;
    live.replaceChildren(...unsettled.map(item => nodeFor(item)));
    if (streaming) {
      const lastNode = live.lastElementChild;
      const target = lastNode?.matches('p, h1, h2, h3, h4, h5, h6') ? lastNode : live;
      target.append(caret);
    } else live.append(caret);
    caret.hidden = !streaming;
    after?.();
  }

  return {
    update(text, streaming, after) {
      pending = { text, streaming, after };
      if (frame === null) frame = requestAnimationFrame(flush);
    },
    dispose() { if (frame !== null) cancelAnimationFrame(frame); },
  };
}
