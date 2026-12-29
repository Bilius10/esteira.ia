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
  el.setAttribute('role', 'status');
  el.setAttribute('aria-live', 'polite');
  el.textContent = message;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 6000);
}

/* ── Tempo relativo ── */

/** Tempo decorrido desde ``ts`` (segundos epoch), em texto curto: 'há 6 min', 'há 1h 5m'. */
export function formatAgo(ts) {
  if (!ts) return '';
  const secs = Math.floor(Date.now() / 1000 - ts);
  if (secs < 60) return 'agora mesmo';
  if (secs < 3600) return `há ${Math.floor(secs / 60)} min`;
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  if (h < 24) return `há ${h}h${m ? ' ' + m + 'm' : ''}`;
  const d = Math.floor(h / 24);
  return d === 1 ? 'há 1 dia' : `há ${d} dias`;
}

/** Duração em segundos como texto: '48m 12s', '1h 6m'. */
export function formatDuration(seconds) {
  const secs = Math.floor(Number(seconds) || 0);
  if (secs < 0) return '--';
  if (secs < 60) return `${secs}s`;
  if (secs < 3600) return `${Math.floor(secs / 60)}m ${secs % 60}s`;
  return `${Math.floor(secs / 3600)}h ${Math.floor((secs % 3600) / 60)}m`;
}

/** Verdadeiro quando o sistema pede menos movimento. */
export function prefersReducedMotion() {
  return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/**
 * Monta um nó. ``attrs`` aceita ``class``, ``text`` (vai como textContent, nunca HTML),
 * ``html`` (só para marcação montada aqui dentro) e qualquer outro atributo; ``on`` recebe
 * ``{evento: função}``. Os filhos podem ser nós ou texto.
 */
export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === 'text') node.textContent = value;
    else if (key === 'html') node.innerHTML = value;
    else if (key === 'on') for (const [ev, fn] of Object.entries(value)) node.addEventListener(ev, fn);
    else if (key === 'class') node.className = value;
    else node.setAttribute(key, value === true ? '' : String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
  }
  return node;
}

/**
 * Atualiza a lista de ``container`` pelos ``items``, por chave, sem trocar o innerHTML.
 *
 * ``key(item)`` identifica o nó (atributo ``data-key``), ``render(item)`` monta um novo e
 * ``signature(item)`` diz quando ele mudou (atributo ``data-sig``). Nó com a mesma assinatura
 * fica intacto; nó alterado é trocado e, se ele tinha o foco, o foco volta ao elemento com o
 * mesmo ``data-focus-key``. Nós novos entram na posição certa e só se movem os que mudaram
 * de lugar. Os que sobram saem. A rolagem não é mexida.
 */
export function reconcile(container, items, { key, render, signature }) {
  const existing = new Map();
  for (const node of Array.from(container.children)) {
    const k = node.getAttribute('data-key');
    if (k === null) node.remove();
    else existing.set(k, node);
  }
  const active = document.activeElement;
  let focusKey = null;
  let focusOwner = null;
  if (active && container.contains(active)) {
    focusKey = active.getAttribute('data-focus-key');
    const owner = active.closest('[data-key]');
    focusOwner = owner ? owner.getAttribute('data-key') : null;
  }
  let restore = null;
  const wanted = [];
  for (const item of items) {
    const k = String(key(item));
    const sig = signature ? String(signature(item)) : '';
    let node = existing.get(k);
    if (node && signature && node.getAttribute('data-sig') !== sig) {
      const fresh = render(item);
      fresh.setAttribute('data-key', k);
      fresh.setAttribute('data-sig', sig);
      node.replaceWith(fresh);
      if (focusOwner === k) restore = fresh;
      node = fresh;
    } else if (!node) {
      node = render(item);
      node.setAttribute('data-key', k);
      if (signature) node.setAttribute('data-sig', sig);
    }
    existing.delete(k);
    wanted.push(node);
  }
  for (const node of existing.values()) node.remove();
  let next = container.firstElementChild;
  for (const node of wanted) {
    if (node === next) {
      next = next.nextElementSibling;
      continue;
    }
    container.insertBefore(node, next);
  }
  if (restore && focusKey) {
    const again = restore.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`);
    if (again) again.focus({ preventScroll: true });
  }
}

/* ── Campos de formulário ── */

/**
 * Um campo: rótulo, controle, dica e o lugar do erro. ``control`` é o nó do campo (que deve
 * ter o ``id`` passado). ``opts``: ``hint`` (dica abaixo), ``optional`` (marca '(opcional)'),
 * ``link`` (nó ao lado do rótulo, ex.: 'Cadastrar conexão').
 */
export function field(id, label, control, { hint = '', optional = false, link = null } = {}) {
  const wrap = el('div', { class: 'f', 'data-field': id });
  const labelEl = el('label', { class: 'lab', for: id }, document.createTextNode(label));
  if (optional) labelEl.appendChild(el('span', { class: 'opt', text: ' (opcional)' }));
  if (link) wrap.appendChild(el('div', { class: 'row between' }, labelEl, link));
  else wrap.appendChild(labelEl);
  wrap.appendChild(control);
  wrap.appendChild(el('span', { class: 'errtxt', id: `${id}-erro`, role: 'alert', hidden: true }));
  if (hint) wrap.appendChild(el('span', { class: 'h', id: `${id}-dica`, text: hint }));
  return wrap;
}

/** Mostra a mensagem de erro do campo e marca o controle. */
export function setFieldError(root, id, text) {
  const wrap = root.querySelector(`[data-field="${CSS.escape(id)}"]`);
  if (!wrap) return;
  wrap.classList.add('bad');
  const error = wrap.querySelector('.errtxt');
  error.textContent = text;
  error.hidden = false;
  const control = wrap.querySelector('input, select, textarea');
  if (control) {
    control.setAttribute('aria-invalid', 'true');
    control.setAttribute('aria-describedby', `${id}-erro`);
  }
}

/** Tira a mensagem de erro do campo. */
export function clearFieldError(root, id) {
  const wrap = root.querySelector(`[data-field="${CSS.escape(id)}"]`);
  if (!wrap) return;
  wrap.classList.remove('bad');
  const error = wrap.querySelector('.errtxt');
  error.textContent = '';
  error.hidden = true;
  const control = wrap.querySelector('input, select, textarea');
  if (control) {
    control.removeAttribute('aria-invalid');
    const hint = wrap.querySelector('.h');
    if (hint) control.setAttribute('aria-describedby', hint.id);
    else control.removeAttribute('aria-describedby');
  }
}

/** Tira todas as mensagens de erro de ``root``. */
export function clearAllFieldErrors(root) {
  for (const wrap of root.querySelectorAll('[data-field].bad')) {
    clearFieldError(root, wrap.getAttribute('data-field'));
  }
}
