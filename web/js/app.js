/**
 * Ponto de entrada: monta o topo fixo, registra as telas no roteador e liga o fluxo ao vivo
 * (um só EventSource do quadro alimenta o quadro, o sino e a tela de Notificações).
 */
import * as attention from './attention.js';
import { fetchRuns } from './api.js';
import { initConfirmModal } from './confirm-modal.js';
import { boardScreen, getSelectedRepoId, invalidateBoard } from './screen-board.js';
import { connectionFormScreen } from './screen-connection-form.js';
import { connectionsScreen } from './screen-connections.js';
import { discoveriesScreen } from './screen-discoveries.js';
import { discoveryAdrScreen } from './screen-discovery-adr.js';
import { discoveryDocsScreen } from './screen-discovery-docs.js';
import { discoveryFormScreen } from './screen-discovery-form.js';
import { discoveryPrdScreen } from './screen-discovery-prd.js';
import { discoveryQuebraScreen } from './screen-discovery-quebra.js';
import { notificationsScreen } from './screen-notifications.js';
import { repoFormScreen } from './screen-repo-form.js';
import { reposScreen } from './screen-repos.js';
import { taskCreatedScreen } from './screen-task-created.js';
import { taskFormScreen } from './screen-task-form.js';
import { taskScreen } from './screen-task.js';
import { currentRoute, registerRoute, startRouter } from './router.js';
import { connectBoardSSE, onBoardEvent } from './sse.js';
import { renderTopbar } from './topbar.js';
import { formatAgo, formatElapsed } from './utils.js';

const RECONNECT_MS = 3000;

// A ordem importa: '#/tarefas/nova' precisa vir antes de '#/tarefas/:id', e
// '#/descobertas/nova', '#/descobertas/:id/adr', '#/descobertas/:id/documentos' e
// '#/descobertas/:id/quebra' antes de '#/descobertas/:id' — sem isso a revisão dos documentos
// e a quebra em tarefas cairiam na tela da fase 1.
const ROUTES = [
  ['#/', boardScreen],
  ['#/notificacoes', notificationsScreen],
  ['#/tarefas/nova', taskFormScreen],
  ['#/tarefas/:id/editar', taskFormScreen],
  ['#/tarefas/:id/criada', taskCreatedScreen],
  ['#/tarefas/:id', taskScreen],
  ['#/repositorios', reposScreen],
  ['#/repositorios/novo', repoFormScreen],
  ['#/repositorios/:id/editar', repoFormScreen],
  ['#/conexoes', connectionsScreen],
  ['#/conexoes/nova', connectionFormScreen],
  ['#/conexoes/:id/editar', connectionFormScreen],
  ['#/descobertas', discoveriesScreen],
  ['#/descobertas/nova', discoveryFormScreen],
  ['#/descobertas/:id/adr', discoveryAdrScreen],
  ['#/descobertas/:id/documentos', discoveryDocsScreen],
  ['#/descobertas/:id/quebra', discoveryQuebraScreen],
  ['#/descobertas/:id', discoveryPrdScreen],
];

const _byPattern = new Map(ROUTES);

/** Segue os eventos do quadro a partir da leitura atual; refaz tudo se a conexão cair. */
async function _connect() {
  let lastId = 0;
  try {
    ({ last_event_id: lastId } = await fetchRuns({ limit: 1 }));
  } catch (err) {
    console.error('Falha ao ler o quadro:', err);
    setTimeout(_connect, RECONNECT_MS);
    return;
  }
  connectBoardSSE(lastId || 0, {}, () => {
    // A conexão caiu: o quadro recarrega e a lista de avisos é lida de novo.
    invalidateBoard();
    attention.load().catch(() => {});
    setTimeout(_connect, RECONNECT_MS);
  });
}

/** Relógio único: atualiza só os textos de tempo, sem redesenhar nada. */
function _tick() {
  for (const node of document.querySelectorAll('[data-elapsed-start]')) {
    const started = Number(node.getAttribute('data-elapsed-start'));
    if (started) node.textContent = formatElapsed(started);
  }
  for (const node of document.querySelectorAll('[data-ago]')) {
    const since = Number(node.getAttribute('data-ago'));
    if (!since) continue;
    const prefix = node.getAttribute('data-ago-prefix');
    node.textContent = prefix ? `${prefix}, ${formatAgo(since)}` : formatAgo(since);
  }
  const route = currentRoute();
  const screen = route ? _byPattern.get(route.pattern) : null;
  if (screen && typeof screen.tick === 'function') screen.tick();
}

function init() {
  initConfirmModal();
  renderTopbar(document.getElementById('topbar'), { repoOf: getSelectedRepoId });
  for (const [pattern, screen] of ROUTES) registerRoute(pattern, screen);

  onBoardEvent('run_updated', ({ run }) => attention.apply(run));
  onBoardEvent('run_deleted', ({ task_id: taskId }) => attention.remove(taskId));

  attention.load().catch((err) => console.error('Falha ao ler as notificações:', err));
  _connect();
  startRouter(document.getElementById('screen'));
  setInterval(_tick, 1000);
}

document.addEventListener('DOMContentLoaded', init);
