/**
 * Aba Alterações do detalhe: um bloco por arquivo com o caminho, quantas linhas entraram e
 * saíram e o conteúdo. Os blocos abertos continuam abertos nas atualizações. A palavra 'diff'
 * não aparece na interface.
 */
import { el, escapeHtml } from './utils.js';

/** Separa o texto das alterações por arquivo, contando as linhas novas e removidas. */
export function parseDiff(text) {
  const files = [];
  for (const line of String(text || '').split('\n')) {
    if (line.startsWith('diff --git ') || !files.length) {
      const match = line.match(/ b\/(.+)$/);
      files.push({ path: match ? match[1] : 'alterações', lines: [], add: 0, del: 0, inHunk: false });
      if (match) continue;
    }
    const file = files[files.length - 1];
    if (line.startsWith('@@')) file.inHunk = true;
    if (!file.inHunk) continue;
    const cls = line.startsWith('@@') ? 'hunk' : line[0] === '+' ? 'add' : line[0] === '-' ? 'del' : '';
    if (cls === 'add') file.add += 1;
    if (cls === 'del') file.del += 1;
    file.lines.push(`<span class="diff-line ${cls}">${escapeHtml(line) || ' '}</span>`);
  }
  return files;
}

/** Quantos arquivos as alterações tocam (para o rótulo da aba). */
export function fileCount(text) {
  return String(text || '').trim() ? parseDiff(text).length : 0;
}

/** Aba Alterações. */
export function createChanges(container) {
  let last = null;

  function paint(text) {
    const files = String(text || '').trim() ? parseDiff(text) : [];
    const open = new Set(Array.from(container.querySelectorAll('details[open]')).map((d) => d.dataset.path));
    container.textContent = '';
    if (!files.length) {
      container.appendChild(el('p', { class: 'hint', text: 'Nenhuma alteração ainda.' }));
      return;
    }
    const add = files.reduce((n, file) => n + file.add, 0);
    const del = files.reduce((n, file) => n + file.del, 0);
    container.appendChild(el('p', {
      class: 'sub',
      text: `${files.length} arquivo${files.length === 1 ? '' : 's'}, ${add} linha${add === 1 ? '' : 's'}`
        + ` nova${add === 1 ? '' : 's'} e ${del} removida${del === 1 ? '' : 's'}.`,
    }));
    for (const file of files) {
      const details = el('details', {
        class: 'diff',
        'data-path': file.path,
        open: open.size ? open.has(file.path) || undefined : true,
      });
      const summary = el('summary', { 'data-focus-key': `file:${file.path}` });
      summary.appendChild(el('span', { text: file.path }));
      summary.appendChild(el('span', { class: 'add', text: `+${file.add}` }));
      summary.appendChild(el('span', { class: 'del', text: `\u2212${file.del}` }));
      details.appendChild(summary);
      const pre = el('pre');
      pre.innerHTML = file.lines.join('') || '<span class="diff-line">Sem alteração de texto</span>';
      details.appendChild(pre);
      container.appendChild(details);
    }
  }

  return {
    update(text) {
      if (text === last) return;
      last = text;
      paint(text);
    },
  };
}
