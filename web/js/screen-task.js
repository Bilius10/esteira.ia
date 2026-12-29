/**
 * Tela de detalhe da tarefa (rota ``#/tarefas/:id``): um bloco de situação com a ação
 * principal, as 14 etapas em 3 fases, as alterações, os logs e o 'Sobre a tarefa'. Parar e
 * Excluir ficam numa zona separada, longe da ação principal, e sempre com confirmação.
 */
import * as api from './api.js';
import * as attention from './attention.js';
import { closeBudgetModal, initBudgetModal, isBudgetModalOpen, openBudgetModal } from './budget-modal.js';
import { clearPlanDraft, closePlanModal, initPlanModal, openPlanModal } from './plan-modal.js';
import { confirmAction } from './confirm-modal.js';
import {
  attentionText, currentStep, failedText, progress, STEP_DOING, stepLabel, TOTAL_STEPS,
} from './phases.js';
import { navigate, setQuery } from './router.js';
import { connectRunSSE, disconnectRunSSE, onBoardEvent } from './sse.js';
import { createChanges, fileCount } from './task-changes.js';
import { createLogs, resetLogState } from './task-logs.js';
import { createSteps } from './task-steps.js';
import { baseBranch, prUrl, renderAbout, runIncomplete } from './task-about.js';
import { el, formatAgo, formatDuration, formatElapsed, prLink, showToast } from './utils.js';

const RECONNECT_MS = 3000;

const TABS = [
  { id: 'etapas', label: 'Etapas' },
  { id: 'alteracoes', label: 'Alterações' },
  { id: 'logs', label: 'Logs' },
];

let _root = null;
let _taskId = null;
let _run = null;
let _tab = 'etapas';
let _openOnLoad = null;
let _parts = null;      // {steps, changes, logs}
let _nodes = null;      // referências do DOM da tela
let _timer = null;
let _unsubscribe = [];
let _modalsReady = false;
let _contextFiles = [];

/** Runs do banco trazem ``step_id`` e uma lista única de logs; em memória, ``id`` e logs por etapa. */
function _normalize(run) {
  const steps = (run.steps || []).map((step) => {
    const id = step.step_id || step.id;
    const logs = step.logs || (run.logs || []).filter((line) => line.step_id === id);
    return { ...step, id, logs, extra: step.extra || {} };
  });
  return { ...run, steps, outputs: run.outputs || {} };
}

function _budgetMark() {
  return _run.steps.map((step) => step.extra && step.extra.budget).find(Boolean) || null;
}

function _budgetPaused() {
  const kind = _run.attention && _run.attention.kind;
  return kind === 'budget' || (_run.status === 'waiting' && Boolean(_budgetMark() || _run.budget_paused));
}

function _checkpoint() {
  return _run.steps.map((step) => step.extra && step.extra.checkpoint).find(Boolean) || null;
}

function _elapsed() {
  if (!_run.started_at) return '';
  const finished = _run.status === 'done' || _run.status === 'error';
  return formatElapsed(_run.started_at, finished ? _run.ended_at : null);
}

/** Última mensagem de erro ou aviso da etapa que falhou. */
function _failureMessage() {
  const failed = _run.steps.filter((step) => step.status === 'error').pop();
  if (!failed) return '';
  const line = (failed.logs || []).filter((l) => l.level === 'ERR' || l.level === 'ERROR' || l.level === 'WARN').pop();
  return line ? String(line.msg || '').replace(/<span[^>]*>|<\/span>/g, '') : '';
}

function _tests() {
  const result = _run.outputs['test_result.json'] || {};
  const failed = Number(result.tests_failed) || 0;
  const run = Number(result.tests_run) || 0;
  return failed > 0 && run > 0 ? { failed, run } : null;
}

/* ── janelas ── */

function _openPlan() {
  const checkpoint = _checkpoint();
  if (checkpoint) openPlanModal(_taskId, checkpoint);
}

function _openBudget() {
  if (!_run || !_budgetPaused()) return;
  const mark = _budgetMark();
  const waiting = _run.steps.find((step) => step.status === 'waiting');
  openBudgetModal(_taskId, {
    used: Math.max(Number(mark && mark.used) || 0, Number(_run.tokens) || 0),
    limit: Number((mark && mark.limit) ?? _run.token_budget) || 0,
    step: (mark && mark.step) ? stepLabel(mark.step) : (waiting ? stepLabel(waiting.id) : ''),
  });
}

async function _decideBudget(decision, limit, taskId) {
  if (!taskId) return;
  try {
    await api.resolveBudget(taskId, decision, limit);
  } catch (err) {
    showToast(err.message);
  }
}

async function _approvePlan(decision, feedback) {
  const taskId = _taskId;
  try {
    await api.resolveCheckpoint(taskId, decision, feedback);
    clearPlanDraft(taskId);
  } catch (err) {
    showToast(err.message);
  }
}

function _initModals() {
  if (_modalsReady) return;
  _modalsReady = true;
  initPlanModal((decision, feedback) => _approvePlan(decision, feedback));
  initBudgetModal((decision, limit, taskId) => _decideBudget(decision, limit, taskId));
}

/* ── bloco de situação ── */

function _button(kind, label, { href = null, onClick = null, cls = '', key = '' } = {}) {
  const attrs = { class: `btn ${cls} big`.trim(), 'data-focus-key': key || label, text: label };
  if (href) return el('a', { ...attrs, href });
  const button = el('button', { type: 'button', ...attrs });
  if (onClick) button.addEventListener('click', onClick);
  return button;
}

async function _act(action) {
  const taskId = _taskId;
  try {
    if (action === 'start') await api.startRun(taskId);
    if (action === 'stop') await api.stopRun(taskId);
    if (action === 'retry') await api.retryRun(taskId);
  } catch (err) {
    showToast(err.message);
  }
}

/** O bloco de situação: tom, motivo, título, explicação e, no máximo, uma ação cheia. */
function _situation() {
  const run = _run;
  const reason = attentionText(run);
  const id = `${run.status}|${run.queued ? 'q' : ''}|${reason ? reason.kind : ''}|${progress(run)}`;
  const parts = { tone: 'calm', why: '', title: '', text: '', detail: '', actions: [], id };

  if (run.status === 'idle' && run.queued) {
    parts.why = 'Na fila';
    parts.title = 'Começa sozinha quando abrir uma vaga';
    parts.text = 'Nada precisa de você agora.';
    parts.actions.push(_button('stop', 'Sair da fila', { onClick: () => _act('stop'), key: 'queue' }));
    return parts;
  }
  if (run.status === 'idle' && runIncomplete(run)) {
    parts.tone = '';
    const issue = run.issue || {};
    parts.why = issue.number ? `Veio da issue #${issue.number}` : 'Veio de uma issue';
    parts.title = 'Complete os dados para poder iniciar';
    parts.text = 'Aberta por alguém de fora do repositório. Leia antes de iniciar.';
    parts.actions.push(_button('complete', 'Completar dados', {
      href: `#/tarefas/${_taskId}/editar`, cls: 'go', key: 'complete',
    }));
    return parts;
  }
  if (run.status === 'idle') {
    parts.title = 'Pronta para iniciar';
    parts.text = 'A esteira prepara o ambiente e monta um plano. Você aprova antes de qualquer'
      + ' código ser escrito.';
    parts.actions.push(_button('edit', 'Editar', { href: `#/tarefas/${_taskId}/editar`, key: 'edit' }));
    parts.actions.push(_button('start', 'Iniciar tarefa', {
      onClick: () => _act('start'), cls: 'main', key: 'start',
    }));
    return parts;
  }
  if (run.status === 'done') {
    const seconds = run.started_at && run.ended_at ? run.ended_at - run.started_at : 0;
    parts.tone = 'good';
    parts.why = 'Tarefa concluída';
    parts.title = `As mudanças estão na branch ${baseBranch(run)}`;
    const bits = [];
    if (seconds > 0) bits.push(`Levou ${formatDuration(seconds)}`);
    bits.push(`${progress(run)} etapas`);
    parts.text = `${bits.join(', com ')}.`;
    const pr = prUrl(run);
    if (pr) {
      const link = el('div');
      link.innerHTML = prLink(pr, 'btn big');
      const node = link.firstElementChild;
      if (node) {
        node.setAttribute('data-focus-key', 'pr');
        node.textContent = 'Ver o Pull Request';
        parts.actions.push(node);
      }
    }
    parts.actions.push(_button('new', 'Nova tarefa', { href: '#/tarefas/nova', cls: 'main', key: 'new' }));
    return parts;
  }
  if (reason && reason.kind === 'plan') {
    const checkpoint = _checkpoint() || {};
    const steps = (checkpoint.steps || []).length;
    parts.tone = '';
    parts.why = 'Agora é com você';
    parts.title = 'Confira o plano antes do código';
    parts.text = steps
      ? `São ${steps} passo${steps === 1 ? '' : 's'}. Se algo estiver errado, peça um ajuste e o plano é refeito.`
      : 'Se algo estiver errado, peça um ajuste e o plano é refeito.';
    // Aprovar só dentro da janela: ninguém aprova um plano sem ler.
    parts.actions.push(_button('plan', 'Ver o plano', { onClick: _openPlan, cls: 'gold', key: 'plan' }));
    return parts;
  }
  if (reason && reason.kind === 'budget') {
    parts.tone = '';
    parts.why = 'Pausada no teto de tokens';
    parts.title = 'Decida se a tarefa continua';
    parts.text = 'Nada mais será enviado ao modelo até você decidir, e o trabalho está guardado.';
    parts.actions.push(_button('budget', 'Decidir', { onClick: _openBudget, cls: 'gold', key: 'budget' }));
    return parts;
  }
  if (reason && reason.kind === 'review') {
    parts.tone = '';
    parts.why = 'Agora é com você';
    parts.title = 'Revise o Pull Request';
    parts.text = 'Aprove para concluir a tarefa. Se pedir ajustes no GitHub, a esteira volta ao'
      + ' trabalho sozinha.';
    const pr = prUrl(run);
    if (pr) {
      const link = el('div');
      link.innerHTML = prLink(pr, 'btn gold big');
      const node = link.firstElementChild;
      if (node) {
        node.setAttribute('data-focus-key', 'review');
        node.textContent = 'Revisar no GitHub';
        parts.actions.push(node);
      }
    }
    return parts;
  }
  if (run.status === 'error') {
    const tests = _tests();
    parts.tone = 'bad';
    parts.why = 'A tarefa parou';
    parts.title = tests
      ? `${tests.failed} de ${tests.run} teste${tests.run === 1 ? '' : 's'} falharam`
      : failedText(run.failed_step);
    const message = _failureMessage().replace(/\s+$/, '');
    parts.text = 'As etapas prontas são mantidas. Tentar de novo recomeça da etapa que falhou.';
    // A última mensagem de erro vai numa linha própria, para não virar um parágrafo só.
    parts.detail = message ? (/[.!?]$/.test(message) ? message : `${message}.`) : '';
    parts.actions.push(_button('retry', 'Tentar de novo', {
      onClick: () => _act('retry'), cls: 'main', key: 'retry',
    }));
    return parts;
  }
  const step = currentStep(run);
  parts.why = run.started_at ? `Em andamento há ${_elapsed()}` : 'Em andamento';
  parts.title = step ? (STEP_DOING[step.id] || stepLabel(step.id)) : 'Em andamento';
  const live = step && step.extra && step.extra.agent_live;
  parts.text = live && live.last_activity_at
    ? `Última atividade ${formatAgo(live.last_activity_at)}. Você não precisa fazer nada agora.`
    : 'Você não precisa fazer nada agora.';
  return parts;
}

function _paintSituation() {
  const parts = _situation();
  const box = _nodes.situation;
  const text = `${parts.text}|${parts.detail}`;
  if (box.dataset.sig !== parts.id || box.dataset.text !== text) {
    const active = document.activeElement;
    const focusKey = active && box.contains(active) ? active.getAttribute('data-focus-key') : null;
    box.dataset.sig = parts.id;
    box.dataset.text = text;
    box.className = `attn ${parts.tone}`.trim();
    box.textContent = '';
    const info = el('div', { class: 'stack tight' });
    if (parts.why) info.appendChild(el('span', { class: 'why', text: parts.why }));
    info.appendChild(el('h2', { text: parts.title }));
    if (parts.text) info.appendChild(el('p', { text: parts.text }));
    if (parts.detail) info.appendChild(el('p', { class: 'small', text: parts.detail }));
    box.appendChild(info);
    if (parts.actions.length) {
      box.appendChild(el('div', { class: 'row' }, ...parts.actions));
    }
    if (focusKey) {
      const again = box.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`);
      if (again) again.focus({ preventScroll: true });
    }
  }
}

/* ── zona de risco ── */

async function _remove() {
  const ok = await confirmAction({
    title: 'Excluir esta tarefa?',
    text: 'O histórico, os artefatos e a cópia local do repositório serão apagados, sem volta.'
      + ' A branch e o Pull Request no GitHub continuam lá.',
    confirmLabel: 'Excluir tarefa',
    tone: 'risk',
  });
  if (!ok) return;
  try {
    await api.deleteRun(_taskId);
    navigate('#/');
  } catch (err) {
    showToast(err.message);
  }
}

async function _stop() {
  const ok = await confirmAction({
    title: 'Parar esta tarefa?',
    text: 'A execução é cancelada e a etapa atual fica com erro. Tentar de novo continua dali.',
    confirmLabel: 'Parar tarefa',
    tone: 'risk',
  });
  if (!ok) return;
  try {
    await api.stopRun(_taskId);
  } catch (err) {
    showToast(err.message);
  }
}

function _paintZone() {
  const zone = _nodes.zone;
  const running = _run.status === 'running' || _run.status === 'waiting';
  const queued = Boolean(_run.queued);
  const kind = queued ? 'queued' : running ? 'stop' : 'delete';
  if (zone.dataset.kind === kind) return;
  zone.dataset.kind = kind;
  zone.textContent = '';
  if (kind === 'queued') return;
  const button = el('button', {
    type: 'button',
    class: 'btn risk',
    'data-focus-key': 'zone',
    text: kind === 'stop' ? 'Parar tarefa' : 'Excluir tarefa',
  });
  button.addEventListener('click', kind === 'stop' ? _stop : _remove);
  zone.appendChild(button);
}

/* ── abas ── */

function _paintTabs() {
  const count = fileCount(_run.outputs._diff || '');
  for (const tab of TABS) {
    const button = _nodes.tabs[tab.id];
    const selected = _tab === tab.id;
    button.setAttribute('aria-selected', String(selected));
    button.tabIndex = selected ? 0 : -1;
    button.textContent = tab.id === 'alteracoes' && count ? `${tab.label} (${count})` : tab.label;
    _nodes.panels[tab.id].hidden = !selected;
  }
}

function _selectTab(id, { focus = false } = {}) {
  _tab = id;
  setQuery({ aba: id === 'etapas' ? null : id });
  _paintTabs();
  if (focus) _nodes.tabs[id].focus();
}

function _onTabKeydown(e) {
  const index = TABS.findIndex((tab) => tab.id === _tab);
  let next = null;
  if (e.key === 'ArrowRight') next = (index + 1) % TABS.length;
  if (e.key === 'ArrowLeft') next = (index - 1 + TABS.length) % TABS.length;
  if (e.key === 'Home') next = 0;
  if (e.key === 'End') next = TABS.length - 1;
  if (next === null) return;
  e.preventDefault();
  _selectTab(TABS[next].id, { focus: true });
}

/* ── tela ── */

function _build(root) {
  const page = el('main', { class: 'page mid' });
  const head = el('div', { class: 'stack tight' });
  head.appendChild(el('a', { class: 'back', href: '#/', text: 'Voltar ao quadro' }));
  const title = el('h1', { text: 'Carregando a tarefa...' });
  const sub = el('span', { class: 'sub' });
  head.append(title, sub);
  page.appendChild(head);

  const situation = el('section', { class: 'attn calm', 'aria-label': 'Situação da tarefa' });
  page.appendChild(situation);

  const cols = el('div', { class: 'cols' });
  const main = el('section');
  const progressRow = el('div', { class: 'row between' });
  const progressText = el('h2', { text: `0 de ${TOTAL_STEPS} etapas prontas` });
  const bar = el('div', { class: 'bar' }, el('i', { style: 'width: 0%' }));
  progressRow.append(progressText, el('div', { class: 'bar-wrap' }, bar));
  main.appendChild(progressRow);

  const tabsNav = el('nav', { class: 'tabs', role: 'tablist', 'aria-label': 'Seções da tarefa' });
  const tabs = {};
  const panels = {};
  for (const tab of TABS) {
    const button = el('button', {
      type: 'button',
      role: 'tab',
      id: `tab-${tab.id}`,
      'aria-controls': `panel-${tab.id}`,
      'aria-selected': String(tab.id === _tab),
      text: tab.label,
    });
    button.addEventListener('click', () => _selectTab(tab.id));
    button.addEventListener('keydown', _onTabKeydown);
    tabsNav.appendChild(button);
    tabs[tab.id] = button;
    panels[tab.id] = el('div', {
      role: 'tabpanel',
      id: `panel-${tab.id}`,
      'aria-labelledby': `tab-${tab.id}`,
      tabindex: '0',
      hidden: tab.id !== _tab || undefined,
    });
  }
  main.appendChild(tabsNav);
  for (const tab of TABS) main.appendChild(panels[tab.id]);
  cols.appendChild(main);

  const aside = el('aside');
  aside.appendChild(el('h2', { text: 'Sobre a tarefa' }));
  const about = el('div');
  const zone = el('div', { class: 'zone' });
  aside.append(about, zone);
  cols.appendChild(aside);
  page.appendChild(cols);
  root.appendChild(page);

  _nodes = { title, sub, situation, progressText, bar, tabs, panels, about, zone };
  _parts = {
    steps: createSteps(panels.etapas, { onOpenPlan: _openPlan }),
    changes: createChanges(panels.alteracoes),
    logs: createLogs(panels.logs),
  };
}

function _subText() {
  const run = _run;
  if (run.status === 'done') {
    const when = run.ended_at
      ? new Date(run.ended_at * 1000).toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' })
      : '';
    return when ? `Concluída em ${when}` : 'Concluída';
  }
  if (run.status === 'idle') return run.queued ? 'Na fila' : 'Ainda não iniciada';
  const reason = run.attention;
  if (reason && reason.since) {
    const text = attentionText(run);
    return `${text ? text.text : 'Esperando por você'} ${formatAgo(reason.since)}`;
  }
  return run.started_at ? `Em andamento há ${_elapsed()}` : 'Em andamento';
}

function _paint() {
  if (!_run || !_nodes) return;
  _nodes.title.textContent = _run.title || 'Tarefa';
  document.title = `${_run.title || 'Tarefa'} · Esteira Agêntica`;
  _nodes.sub.textContent = _subText();
  _paintSituation();
  const done = progress(_run);
  _nodes.progressText.textContent = `${done} de ${TOTAL_STEPS} etapas prontas`;
  _nodes.bar.firstElementChild.style.width = `${Math.round((done / TOTAL_STEPS) * 100)}%`;
  _nodes.bar.setAttribute('role', 'img');
  _nodes.bar.setAttribute('aria-label', `${done} de ${TOTAL_STEPS} etapas prontas`);
  _nodes.bar.classList.toggle('y', Boolean(_run.attention));
  _paintTabs();
  _paintZone();
  _parts.steps.update(_run);
  _parts.changes.update(_run.outputs._diff || '');
  _parts.logs.update(_run);
  renderAbout(_nodes.about, _run, { contextFiles: _contextFiles });
}

async function _loadContext() {
  const taskId = _taskId;
  try {
    const files = await api.fetchContextFiles(taskId);
    if (taskId !== _taskId) return;
    _contextFiles = Array.isArray(files) ? files : (files.files || []);
    if (_run && _nodes) renderAbout(_nodes.about, _run, { contextFiles: _contextFiles });
  } catch {
    // Sem artefatos ainda: o bloco só não mostra os arquivos.
  }
}

function _reconnectLater(taskId) {
  clearTimeout(_timer);
  _timer = setTimeout(() => {
    if (taskId === _taskId) _refresh();
  }, RECONNECT_MS);
}

function _applyOpenRequest() {
  if (!_openOnLoad) return;
  const what = _openOnLoad;
  _openOnLoad = null;
  setQuery({ abrir: null });
  if (what === 'plano') _openPlan();
  if (what === 'teto') _openBudget();
}

async function _refresh() {
  const taskId = _taskId;
  if (!taskId) return;
  let run;
  try {
    run = await api.fetchRunDetail(taskId);
  } catch (err) {
    if (taskId !== _taskId) return;
    if (_run && err.status !== 404) {
      _reconnectLater(taskId);
      return;
    }
    showToast(`Não foi possível abrir a tarefa: ${err.message}`);
    navigate('#/');
    return;
  }
  if (taskId !== _taskId) return;
  _run = _normalize(run);
  _paint();
  _applyOpenRequest();
  _loadContext();

  // Uma tarefa concluída lida do banco não tem eventos para acompanhar.
  if (run.last_event_id === undefined) return;
  connectRunSSE(taskId, run.last_event_id, {
    step: ({ step }) => _onStep(step),
    log: ({ step_id: stepId, line }) => _onLog(stepId, line),
    run: ({ run: data }) => {
      Object.assign(_run, data);
      _paint();
    },
    context: () => _loadContext(),
    diff: ({ diff }) => {
      _run.outputs._diff = diff;
      _parts.changes.update(diff || '');
      _paintTabs();
    },
  }, () => _reconnectLater(taskId));
}

function _onStep(data) {
  const index = _run.steps.findIndex((step) => step.id === data.id);
  if (index < 0) return;
  _run.steps[index] = { ...data, extra: data.extra || {} };
  if (!_run.steps.some((step) => step.extra.checkpoint)) closePlanModal();
  if (!_budgetMark() && isBudgetModalOpen()) closeBudgetModal();
  _paint();
}

function _onLog(stepId, line) {
  const step = _run.steps.find((item) => item.id === stepId);
  if (!step) return;
  step.logs.push(line);
  _parts.steps.update(_run);
  _parts.logs.update(_run);
}

export const taskScreen = {
  mount(root, params, query) {
    _initModals();
    _root = root;
    _taskId = params.id;
    _run = null;
    _contextFiles = [];
    _tab = TABS.some((tab) => tab.id === query.aba) ? query.aba : 'etapas';
    _openOnLoad = query.abrir === 'plano' || query.abrir === 'teto' ? query.abrir : null;
    resetLogState();
    _build(root);
    _refresh();
    _unsubscribe = [
      onBoardEvent('run_deleted', ({ task_id: taskId }) => {
        if (String(taskId) !== String(_taskId)) return;
        showToast('Esta tarefa foi excluída');
        navigate('#/');
      }),
      onBoardEvent('run_updated', ({ run }) => attention.apply(run)),
    ];
  },
  update(params, query) {
    const tab = TABS.some((item) => item.id === query.aba) ? query.aba : 'etapas';
    if (tab !== _tab) {
      _tab = tab;
      _paintTabs();
    }
    if (query.abrir === 'plano' || query.abrir === 'teto') {
      _openOnLoad = query.abrir;
      if (_run) _applyOpenRequest();
    }
  },
  unmount() {
    clearTimeout(_timer);
    disconnectRunSSE();
    for (const off of _unsubscribe) off();
    _unsubscribe = [];
    _taskId = null;
    _run = null;
    _nodes = null;
    _parts = null;
    _root = null;
  },
  tick() {
    if (!_run || !_nodes) return;
    if (_run.status === 'running' || _run.status === 'waiting') {
      _nodes.sub.textContent = _subText();
      _parts.steps.tick();
    }
  },
};
