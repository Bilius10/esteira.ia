/**
 * Card do quadro e linha das Concluídas. O card mostra, nesta ordem: a issue de origem, o
 * título (link para o detalhe), o repositório, a barra de progresso, a linha de situação (com
 * o motivo da espera quando há), a conexão e o modelo e, quando cabe, uma ação.
 */
import { startRun } from './api.js';
import {
  attentionText, columnOf, progress, runRepoName, statusText, TOTAL_STEPS,
} from './phases.js';
import { el, escapeHtml, formatElapsed, formatDuration, showToast } from './utils.js';

const GITHUB_URL = /^https:\/\/github\.com\//;

export const EXTERNAL_AUTHOR_WARNING = 'Aberta por alguém de fora do repositório. Leia antes de iniciar.';
export const ISSUE_CHANGED_WARNING = 'Issue alterada no GitHub. Revise a tarefa antes de iniciar.';
export const ISSUE_CLOSED_WARNING = 'Issue fechada no GitHub.';

/** Link da issue só quando aponta para o GitHub (https); qualquer outra coisa vira ''. */
export function safeIssueUrl(url) {
  return typeof url === 'string' && GITHUB_URL.test(url) ? url : '';
}

/** Badge "Issue #N" (com link seguro) e as etiquetas. Todo texto do GitHub é escapado. */
export function issueBadgesHtml(issue) {
  if (!issue) return '';
  const number = Number(issue.number);
  const text = `Issue #${Number.isFinite(number) ? number : ''}`;
  const url = safeIssueUrl(issue.url);
  const badge = url
    ? `<a class="tag" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(text)}</a>`
    : `<span class="tag">${escapeHtml(text)}</span>`;
  const labels = (Array.isArray(issue.labels) ? issue.labels : [])
    .map((label) => `<span class="tag n">${escapeHtml(String(label))}</span>`)
    .join('');
  return `<div class="tags">${badge}${labels}</div>`;
}

/**
 * Texto "conexão · modelo" da tarefa (texto puro: quem monta HTML precisa escapar).
 * As tarefas antigas, sem ``connection_name``, mostram só o modelo.
 */
export function cardModelText(run) {
  const model = (run && run.model) || 'default';
  const name = run && run.connection_name;
  return name ? `${name} · ${model}` : model;
}

/** Avisos da issue que valem para esta tarefa. */
export function issueWarnings(run) {
  const issue = run && run.issue;
  if (!issue) return [];
  const list = [];
  if (!issue.trusted) list.push(EXTERNAL_AUTHOR_WARNING);
  if (issue.changed) list.push(ISSUE_CHANGED_WARNING);
  if (issue.closed) list.push(ISSUE_CLOSED_WARNING);
  return list;
}

function _taskId(run) {
  return run.task_id || run.id;
}

function _elapsed(run) {
  if (!run.started_at) return '';
  const finished = run.status === 'done' || run.status === 'error';
  return formatElapsed(run.started_at, finished ? run.ended_at : null);
}

function _startButton(run) {
  const taskId = _taskId(run);
  const button = el('button', {
    type: 'button',
    class: 'btn line',
    'data-focus-key': 'start',
    'aria-label': `Iniciar ${run.title || 'tarefa'}`,
    text: 'Iniciar',
  });
  button.addEventListener('click', async () => {
    button.disabled = true;
    button.textContent = 'Iniciando...';
    try {
      await startRun(taskId);
    } catch (err) {
      showToast(err.message);
      button.disabled = false;
      button.textContent = 'Iniciar';
    }
  });
  return button;
}

function _action(run) {
  const taskId = _taskId(run);
  const attention = run.attention;
  if (attention && attention.kind === 'budget') {
    return el('a', {
      class: 'btn gold',
      href: `#/tarefas/${taskId}?abrir=teto`,
      'data-focus-key': 'decide',
      text: 'Decidir',
    });
  }
  if (run.status === 'idle' && !run.queued) {
    if (run.needs_completion) {
      return el('a', {
        class: 'btn line',
        href: `#/tarefas/${taskId}/editar`,
        'data-focus-key': 'complete',
        text: 'Completar dados',
      });
    }
    return _startButton(run);
  }
  return null;
}

/** Assinatura do card: muda quando algo visível muda. */
export function cardSignature(run) {
  const attention = run.attention ? `${run.attention.kind}:${run.attention.since || ''}` : '';
  return [
    columnOf(run), run.status, run.phase, run.queued ? 1 : 0, run.needs_completion ? 1 : 0,
    progress(run), attention, run.tokens || 0, run.token_budget || 0, run.pr_url || '',
    run.failed_step || '', run.title || '', run.repo_url || '', cardModelText(run),
    (run.issue && `${run.issue.number}:${run.issue.changed ? 1 : 0}:${run.issue.closed ? 1 : 0}:${run.issue.trusted ? 1 : 0}`) || '',
  ].join('|');
}

/** Monta o card da tarefa, seguindo os estados do quadro. */
export function renderCard(run) {
  const taskId = _taskId(run);
  const attention = attentionText(run);
  const done = progress(run);
  const running = run.status === 'running' || run.status === 'waiting';
  const card = el('article', {
    class: `card${attention ? ` attn-${attention.kind}` : ''}`,
    'aria-labelledby': `card-title-${taskId}`,
  });

  const badges = issueBadgesHtml(run.issue);
  if (badges) card.insertAdjacentHTML('beforeend', badges);

  card.appendChild(el('h3', { id: `card-title-${taskId}` },
    el('a', { href: `#/tarefas/${taskId}`, 'data-focus-key': 'title', text: run.title || 'Tarefa' })));

  const repo = runRepoName(run);
  if (repo) card.appendChild(el('span', { class: 'meta', text: repo }));

  if (running && done > 0) {
    const pct = Math.round((done / TOTAL_STEPS) * 100);
    card.appendChild(el('div', {
      class: `bar${attention ? ' y' : ''}`,
      role: 'img',
      'aria-label': `${done} de ${TOTAL_STEPS} etapas prontas`,
    }, el('i', { style: `width: ${pct}%` })));
  }

  const situation = attention ? attention.text : statusText(run);
  if (situation) {
    // Amarelo também quando a tarefa ainda não pode começar: falta completar ou a issue mudou.
    const issue = run.issue || {};
    const waits = Boolean(attention) || run.needs_completion || issue.closed || issue.changed;
    card.appendChild(el('span', { class: `st${waits ? ' y' : ''}`, text: situation }));
  }

  for (const warning of issueWarnings(run)) {
    card.appendChild(el('span', { class: 'warn', text: warning }));
  }

  const meta = el('span', { class: 'meta' });
  const live = run.status === 'running' || run.status === 'waiting';
  if (run.started_at) {
    meta.appendChild(el('span', {
      'data-elapsed-start': live ? run.started_at : null,
      text: _elapsed(run),
    }));
    meta.appendChild(document.createTextNode(' · '));
  }
  meta.appendChild(el('span', { text: cardModelText(run) }));
  card.appendChild(meta);

  const action = _action(run);
  if (action) card.appendChild(action);

  return card;
}

/** Linha compacta de uma tarefa concluída. */
export function renderDoneItem(run) {
  const taskId = _taskId(run);
  const seconds = run.started_at && run.ended_at ? run.ended_at - run.started_at : 0;
  const parts = [];
  if (seconds > 0) parts.push(`Levou ${formatDuration(seconds)}`);
  if (run.issue_closed) parts.push('issue fechada');
  return el('li', {},
    el('a', { href: `#/tarefas/${taskId}`, 'data-focus-key': 'title', text: run.title || 'Tarefa' }),
    parts.length ? el('span', { class: 'meta', text: parts.join(' · ') }) : null);
}

/** Assinatura da linha das Concluídas. */
export function doneSignature(run) {
  return [run.title || '', run.ended_at || '', run.started_at || '', run.issue_closed ? 1 : 0].join('|');
}
