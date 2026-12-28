export function formatElapsed(startedAt, endedAt = null) {
  if (!startedAt) return '--';
  const secs = Math.floor((endedAt || Date.now() / 1000) - startedAt);
  if (secs < 0) return '--';
  if (secs < 3600) {
    const m = Math.floor(secs / 60);
    const s = secs % 60;
    return `${m}m ${s}s`;
  }
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  return `${h}h ${m}m`;
}

export function truncate(text, maxLen) {
  if (!text) return '';
  return text.length > maxLen ? text.slice(0, maxLen) + '...' : text;
}

export function repoShortName(url) {
  if (!url) return '';
  const m = url.match(/github\.com\/(.+?)(?:\.git)?$/);
  return m ? m[1] : url;
}

export function escapeHtml(str) {
  if (!str) return '';
  const el = document.createElement('span');
  el.textContent = str;
  return el.innerHTML.replace(/"/g, '&quot;');
}

/* ── Tokens ── */
const _tokenNumber = new Intl.NumberFormat('pt-BR', { maximumFractionDigits: 1 });

/**
 * Quantidade de tokens resumida, em pt-BR: abaixo de mil, o número; depois, com no máximo uma
 * casa decimal e o sufixo 'k' ou 'M' (ex.: 950, 500k, 503,1k, 1,2M).
 */
export function formatTokens(n) {
  const value = Math.max(0, Number(n) || 0);
  if (value < 1000) return String(Math.round(value));
  const thousands = Math.round(value / 100) / 10;
  if (thousands < 1000) return `${_tokenNumber.format(thousands)}k`;
  return `${_tokenNumber.format(Math.round(value / 100000) / 10)}M`;
}

/**
 * Lê um número de tokens digitado, aceitando separador de milhar ('1.000.000', '500 000',
 * '500_000'). Devolve o inteiro positivo ou ``null`` quando o texto não serve.
 */
export function parseTokenCount(text) {
  const clean = String(text ?? '').replace(/[\s\u00a0\u202f._]/g, '');
  if (!/^\d+$/.test(clean)) return null;
  const value = Number(clean);
  return Number.isSafeInteger(value) && value > 0 ? value : null;
}

/** Número de tokens com separador de milhar, para preencher os campos (ex.: 1.000.000). */
export function formatTokenInput(n) {
  const value = Number(n);
  if (n === null || n === undefined || !Number.isFinite(value) || value <= 0) return '';
  return Math.round(value).toLocaleString('pt-BR');
}

/** Botão para o Pull Request; vazio enquanto ele não existe. */
export function prLink(url, className) {
  if (!/^https:\/\//.test(url || '')) return '';
  const number = (url.match(/\/pull\/(\d+)/) || [])[1];
  return `<a class="${className}" href="${escapeHtml(url)}" target="_blank" rel="noopener">Abrir PR${number ? ' #' + number : ''} \u2197</a>`;
}

/** Faz Enter e Espaço valerem como clique em ``el`` (não nos botões dentro dele). */
export function clickOnKeys(el, selector) {
  el.addEventListener('keydown', (e) => {
    if ((e.key !== 'Enter' && e.key !== ' ') || !e.target.matches(selector)) return;
    e.preventDefault();
    e.target.click();
  });
}

export function showToast(message) {
  const el = document.createElement('div');
  el.className = 'toast';
  el.setAttribute('role', 'alert');
  el.textContent = message;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 6000);
}
