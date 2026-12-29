/**
 * Bloco 'Sobre a tarefa' (coluna lateral do detalhe): repositório e branch base, conexão e
 * modelo, tokens com a barra do teto, issue de origem e o fechamento dela, Pull Request,
 * anexos e os arquivos gerados pelos agentes. Os blocos abertos continuam abertos.
 */
import { cardModelText, issueBadgesHtml } from './card.js';
import { tokensText } from './phases.js';
import { el, escapeHtml, formatTokens, prLink, repoShortName } from './utils.js';

function _input(run) {
  return (run.outputs && run.outputs['task_input.json']) || run.task_input || {};
}

/** Teto da tarefa (``null`` = sem limite). O valor ao vivo vence o guardado no task_input. */
export function budgetLimit(run) {
  const settings = _input(run).settings || {};
  const value = 'token_budget' in run ? run.token_budget : (settings.token_budget ?? null);
  if (value === null || value === undefined) return null;
  const limit = Number(value);
  return Number.isFinite(limit) && limit > 0 ? limit : null;
}

/** Issue do GitHub de onde a tarefa veio (ou ``null``). */
export function runIssue(run) {
  return run.issue ?? _input(run).issue ?? null;
}

/** Tarefa importada de uma issue que ainda precisa ter os dados completados. */
export function runIncomplete(run) {
  return Boolean(run.needs_completion ?? _input(run).needs_completion);
}

/** "conexão · modelo" da tarefa. */
export function runConnectionText(run) {
  const input = _input(run);
  return cardModelText({
    connection_name: run.connection_name || input.connection_name || '',
    model: run.model || input.model || '',
  });
}

/** Branch base da tarefa. */
export function baseBranch(run) {
  return (_input(run).settings || {}).base_branch || run.base_branch || 'main';
}

/** O Pull Request da tarefa, quando já existe. */
export function prUrl(run) {
  return run.pr_url || ((run.outputs && run.outputs['pr_result.json']) || {}).pr_url || '';
}

function _row(term, value) {
  const dd = el('dd');
  if (typeof value === 'string') dd.textContent = value;
  else dd.appendChild(value);
  return el('div', {}, el('dt', { text: term }), dd);
}

function _issueClose(run) {
  const info = (run.outputs && run.outputs['issue_close.json']) || {};
  const closed = run.issue_closed ?? Boolean(info.closed || info.already_closed);
  const error = run.issue_close_error ?? info.error ?? '';
  if (closed) return el('span', { class: 'ok', text: 'Issue fechada no GitHub' });
  if (error) {
    return el('span', {
      class: 'warn',
      role: 'status',
      text: `Não foi possível fechar a issue: ${error}`,
    });
  }
  return null;
}

/** Monta (ou atualiza) o 'Sobre a tarefa' em ``container``. */
export function renderAbout(container, run, { contextFiles = [] } = {}) {
  const open = new Set(Array.from(container.querySelectorAll('details[open]')).map((d) => d.dataset.name));
  container.textContent = '';
  const facts = el('dl', { class: 'facts' });

  const repo = repoShortName(run.repo_url);
  facts.appendChild(_row('Repositório', `${repo || 'repositório'}, branch base ${baseBranch(run)}`));
  facts.appendChild(_row('Conexão e modelo', runConnectionText(run)));

  const amounts = tokensText(run);
  if (amounts) {
    const limit = budgetLimit(run);
    const used = Math.max(0, Number(run.tokens) || 0);
    const value = el('div', { class: 'stack tight' }, el('span', { text: amounts }));
    if (limit) {
      const pct = Math.round((used / limit) * 100);
      value.appendChild(el('div', {
        class: `bar${used >= limit ? ' y' : ''}`,
        role: 'img',
        'aria-label': `${pct}% do teto de tokens`,
      }, el('i', { style: `width: ${Math.min(100, pct)}%` })));
      value.appendChild(el('span', { class: 'small', text: `${pct}% do teto de ${formatTokens(limit)}` }));
    }
    facts.appendChild(_row('Tokens usados', value));
  }

  const issue = runIssue(run);
  if (issue) {
    const box = el('div', { class: 'stack tight' });
    box.insertAdjacentHTML('beforeend', issueBadgesHtml(issue));
    const close = _issueClose(run);
    if (close) box.appendChild(close);
    facts.appendChild(_row('Issue de origem', box));
  }

  const pr = prUrl(run);
  if (pr) {
    const box = el('div');
    box.innerHTML = prLink(pr, 'btn line');
    facts.appendChild(_row('Pull Request', box));
  }

  const attachments = _input(run).attachments || [];
  if (attachments.length) {
    const list = el('ul', { class: 'att-list' });
    for (const item of attachments) {
      list.appendChild(el('li', { text: typeof item === 'string' ? item : (item.name || '') }));
    }
    facts.appendChild(_row('Anexos', list));
  }
  container.appendChild(facts);

  if (contextFiles.length) {
    const box = el('div', { class: 'stack tight' });
    box.appendChild(el('h3', { text: 'Arquivos gerados' }));
    for (const file of contextFiles) {
      const details = el('details', {
        class: 'file',
        'data-name': file.name,
        open: open.has(file.name) || undefined,
      });
      details.appendChild(el('summary', { 'data-focus-key': `ctx:${file.name}`, text: file.name }));
      const pre = el('pre');
      pre.innerHTML = escapeHtml(file.content || '');
      details.appendChild(pre);
      box.appendChild(details);
    }
    container.appendChild(box);
  }
}
