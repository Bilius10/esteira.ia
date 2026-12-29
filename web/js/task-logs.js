/**
 * Aba Logs do detalhe e a formatação das linhas de log, usada também pela aba Etapas.
 *
 * As linhas longas aparecem resumidas, com 'mostrar tudo'; o que está expandido vale nas duas
 * abas. A rolagem automática só acontece quando o usuário já está no fim da lista.
 */
import { stepLabel, STEP_LABELS } from './phases.js';
import { el, escapeHtml } from './utils.js';

/* Acima disso (sem contar as tags de realce), ou com quebra de linha, o log vem resumido. */
const LONG_LOG_CHARS = 160;

const NIVEL = { INFO: 'Informação', WARN: 'Aviso', ERR: 'Erro', ERROR: 'Erro', DEBUG: 'Detalhe' };

/* Linhas longas expandidas, por chave `${step.id}:${índice}`; vale nas duas abas. */
const _expanded = new Set();

/** Esquece o que estava expandido (ao abrir outra tarefa). */
export function resetLogState() {
  _expanded.clear();
}

/**
 * O servidor já escapa o que vem do agente (``&lt;``). Aqui tudo é escapado de novo, só os
 * realces permitidos viram markup e, por último, as entidades escapadas duas vezes voltam a
 * ser entidades: ``&lt;`` aparece como ``<`` literal, sem virar tag.
 */
export function logMessage(msg) {
  return escapeHtml(msg)
    .replace(
      /&lt;span class=&quot;(file|hi|ok|err)&quot;&gt;([\s\S]*?)&lt;\/span&gt;/g,
      '<span class="log-$1">$2</span>',
    )
    .replace(/&amp;(lt|gt|amp);/g, '&$1;');
}

/** Texto da mensagem sem as tags de realce: o que a pessoa lê. */
export function plainLog(msg) {
  return msg.replace(/<span[^>]*>|<\/span>/g, '');
}

export function isLongLog(msg) {
  return plainLog(msg).length > LONG_LOG_CHARS || msg.includes('\n');
}

/** Primeira linha, cortada no limite, sem deixar uma entidade (``&lt;``) pela metade no fim. */
export function logSummary(msg) {
  const firstLine = plainLog(msg).split('\n')[0];
  return firstLine.slice(0, LONG_LOG_CHARS).replace(/&[#a-zA-Z0-9]*$/, '');
}

/** Uma linha de log em HTML. ``key`` liga o botão 'mostrar tudo' das duas abas. */
export function logLineHtml(line, { stepTitle = '', key = '' } = {}) {
  const level = line.level || 'INFO';
  const msg = line.msg || '';
  let cls = 'log-line';
  let content = logMessage(msg);
  if (key && isLongLog(msg)) {
    // O texto completo fica sempre no DOM; o CSS mostra o resumo ou ele.
    const open = _expanded.has(key);
    cls += open ? ' long expanded' : ' long';
    content = `<span class="log-msg-short">${logMessage(logSummary(msg))}\u2026</span>`
      + `<span class="log-msg-full">${content}</span>`
      + `<button type="button" class="log-toggle" data-log-toggle="${escapeHtml(key)}"`
      + ` data-focus-key="log:${escapeHtml(key)}" aria-expanded="${open}">`
      + `${open ? 'recolher' : 'mostrar tudo'}</button>`;
  }
  return `<div class="${cls}">`
    + `<span class="log-ts">${escapeHtml(line.ts || '')}</span>`
    + `<span class="log-level ${level}" title="${escapeHtml(NIVEL[level] || level)}">${escapeHtml(NIVEL[level] || level)}</span>`
    + (stepTitle ? `<span class="log-step">${escapeHtml(stepTitle)}</span>` : '')
    + `<span class="log-msg">${content}</span></div>`;
}

/** Expande ou recolhe uma linha longa, no lugar, em todas as abas que a mostram. */
export function toggleLog(button, scope = document) {
  const key = button.dataset.logToggle;
  if (!key) return;
  const open = !_expanded.has(key);
  if (open) _expanded.add(key);
  else _expanded.delete(key);
  scope.querySelectorAll(`[data-log-toggle="${CSS.escape(key)}"]`).forEach((node) => {
    const line = node.closest('.log-line');
    if (line) line.classList.toggle('expanded', open);
    node.setAttribute('aria-expanded', String(open));
    node.textContent = open ? 'recolher' : 'mostrar tudo';
  });
}

/** A caixa está rolada até o fim (ou quase)? */
export function isAtBottom(node) {
  return node.scrollHeight - node.scrollTop - node.clientHeight < 50;
}

/** Aba Logs: filtro por etapa, contagem e as linhas. */
export function createLogs(container) {
  let filter = '';
  let run = null;

  const bar = el('div', { class: 'row between' });
  const label = el('label', { class: 'row' }, el('span', { class: 'sub', text: 'Etapa' }));
  const select = el('select', { 'data-focus-key': 'log-filter', 'aria-label': 'Filtrar os logs por etapa' });
  label.appendChild(select);
  const total = el('span', { class: 'small' });
  bar.append(label, total);

  const view = el('div', { class: 'log logs-view' });
  container.append(bar, view);

  select.addEventListener('change', () => {
    filter = select.value;
    paint();
  });
  view.addEventListener('click', (e) => {
    const button = e.target.closest('[data-log-toggle]');
    if (button) toggleLog(button, container);
  });

  function steps() {
    return ((run && run.steps) || []).filter((step) => (step.logs || []).length);
  }

  function paint() {
    const withLogs = steps();
    const ids = withLogs.map((step) => step.id);
    const options = ['<option value="">Todas as etapas</option>']
      .concat(ids.map((id) => `<option value="${escapeHtml(id)}">${escapeHtml(STEP_LABELS[id] || stepLabel(id))}</option>`));
    const html = options.join('');
    if (select.innerHTML !== html) select.innerHTML = html;
    if (filter && !ids.includes(filter)) filter = '';
    select.value = filter;

    const shown = withLogs.filter((step) => !filter || step.id === filter);
    const lines = shown.flatMap((step) => (step.logs || []).map((line, i) => logLineHtml(line, {
      stepTitle: filter ? '' : (STEP_LABELS[step.id] || stepLabel(step.id)),
      key: `${step.id}:${i}`,
    })));
    total.textContent = `${lines.length} linha${lines.length === 1 ? '' : 's'}`;
    const follow = isAtBottom(view);
    const active = document.activeElement;
    const focusKey = active && view.contains(active) ? active.getAttribute('data-focus-key') : null;
    view.innerHTML = lines.join('')
      || '<p class="hint">Os logs aparecem aqui quando a tarefa começar.</p>';
    if (follow) view.scrollTop = view.scrollHeight;
    if (focusKey) {
      const again = view.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`);
      if (again) again.focus({ preventScroll: true });
    }
  }

  return {
    update(next) {
      run = next;
      paint();
    },
  };
}
