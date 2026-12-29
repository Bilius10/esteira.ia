/**
 * Tela Quadro (rota ``#/``): 5 colunas, seletor de repositório, faixa do repositório
 * escolhido, estados de carregamento e de falha e o primeiro uso.
 *
 * As tarefas conhecidas ficam no módulo e continuam sendo atualizadas pelos eventos do quadro
 * mesmo com a tela desmontada, para que voltar ao quadro não precise recarregar tudo.
 */
import {
  fetchConnectionKinds, fetchHealth, fetchRepos, fetchRuns, fetchSummary, syncRepo,
} from './api.js';
import { cardSignature, doneSignature, renderCard, renderDoneItem } from './card.js';
import { renderFirstUse, shouldShowFirstUse } from './first-use.js';
import { COLUMNS, columnOf } from './phases.js';
import { onBoardEvent, onBoardLost } from './sse.js';
import { refreshTopbar } from './topbar.js';
import { el, reconcile, showToast } from './utils.js';

const STORAGE_KEY = 'esteira.repoTab';
const RETRY_MS = 3000;
const DONE_PREVIEW = 4;

const _runs = new Map();
let _repos = [];
let _total = 0;
let _health = null;
let _kinds = null;
let _selected = null;     // id do repositório escolhido; null = "Todos"
let _started = false;
let _loaded = false;

let _root = null;
let _columns = null;      // {id: container}
let _counts = null;       // {id: span}
let _doneAll = false;
let _retryTimer = null;
let _syncing = false;

function _key(run) {
  return String(run.task_id || run.id || '');
}

function _readStored() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const id = Number(raw);
    return Number.isInteger(id) && id > 0 ? id : null;
  } catch {
    return null;
  }
}

function _persist() {
  try {
    if (_selected === null) localStorage.removeItem(STORAGE_KEY);
    else localStorage.setItem(STORAGE_KEY, String(_selected));
  } catch {
    // Sem localStorage (modo privado, cota): a escolha só não é lembrada.
  }
}

/** O repositório escolhido no quadro (``null`` = todos). Usado pelo topo. */
export function getSelectedRepoId() {
  return _selected;
}

/** Escolhe o repositório do quadro de fora da tela (ex.: 'Ver tarefas' na lista). */
export function selectRepo(repoId) {
  const id = repoId === null || repoId === undefined || repoId === '' ? null : Number(repoId);
  _selected = Number.isFinite(id) ? id : null;
  _persist();
}

function _repo(id) {
  return _repos.find((repo) => String(repo.id) === String(id)) || null;
}

function _merge(runs) {
  for (const run of runs || []) {
    const key = _key(run);
    if (!key) continue;
    _runs.set(key, { ..._runs.get(key), ...run });
  }
}

function _visible() {
  const list = [];
  for (const run of _runs.values()) {
    if (_selected !== null && String(run.repo_id) !== String(_selected)) continue;
    list.push(run);
  }
  return list;
}

/** Mais recentes primeiro; tarefas ainda sem ``created_at`` vão no topo. */
function _byNewest(a, b) {
  const ta = a.created_at ?? Number.POSITIVE_INFINITY;
  const tb = b.created_at ?? Number.POSITIVE_INFINITY;
  return ta === tb ? 0 : (tb > ta ? 1 : -1);
}

function _byEnded(a, b) {
  return (b.ended_at || b.created_at || 0) - (a.ended_at || a.created_at || 0);
}

/* ── eventos do quadro (valem mesmo com a tela desmontada) ── */

function init() {
  if (_started) return;
  _started = true;
  onBoardEvent('run_updated', ({ run }) => {
    const key = _key(run);
    if (!key) return;
    const previous = _runs.get(key);
    _runs.set(key, {
      ...previous,
      ...run,
      created_at: (previous && previous.created_at) ?? run.created_at ?? Date.now() / 1000,
    });
    _paint();
  });
  onBoardEvent('run_deleted', ({ task_id: taskId }) => {
    _runs.delete(String(taskId));
    _paint();
  });
  onBoardEvent('repo_synced', () => {
    _reloadRepos();
  });
  onBoardLost(() => {
    _loaded = false;
  });
}

async function _reloadRepos() {
  try {
    const [{ repos }, summary] = await Promise.all([fetchRepos(), fetchSummary()]);
    _repos = repos || [];
    _total = summary.total || 0;
    if (_selected !== null && !_repo(_selected)) {
      _selected = null;
      _persist();
    }
    if (_root) _render();
  } catch (err) {
    console.error('Falha ao recarregar os repositórios:', err);
  }
}

/* ── carregamento ── */

async function _load() {
  const selected = _selected;
  const requests = [
    fetchRuns({ limit: 200 }),
    fetchRepos(),
    fetchSummary(),
    fetchHealth().catch(() => null),
  ];
  if (selected !== null) requests.push(fetchRuns({ repoId: selected, limit: 200 }));
  const [runs, repos, summary, health, repoRuns] = await Promise.all(requests);
  _runs.clear();
  _merge(runs.runs || []);
  if (repoRuns) _merge(repoRuns.runs || []);
  _repos = repos.repos || [];
  _total = summary.total || 0;
  _health = health;
  if (_selected !== null && !_repo(_selected)) {
    _selected = null;
    _persist();
  }
  if (shouldShowFirstUse({ health: _health, total: _total }) && !_kinds) {
    try {
      const { kinds } = await fetchConnectionKinds();
      _kinds = kinds || [];
    } catch {
      _kinds = [];
    }
  }
  // As tarefas concluídas do banco (fora da memória) não vêm na primeira página.
  try {
    const done = await fetchRuns({
      phase: 'concluida', limit: 1000, ...(selected !== null ? { repoId: selected } : {}),
    });
    _merge(done.runs || []);
  } catch (err) {
    console.error('Falha ao carregar as tarefas concluídas:', err);
  }
  _loaded = true;
}

async function _loadRepoRuns(repoId) {
  try {
    const [{ runs }, done] = await Promise.all([
      fetchRuns({ repoId, limit: 200 }),
      fetchRuns({ repoId, phase: 'concluida', limit: 1000 }),
    ]);
    if (_selected !== repoId) return;
    _merge(runs || []);
    _merge(done.runs || []);
    _paint();
  } catch (err) {
    console.error('Falha ao carregar as tarefas do repositório:', err);
  }
}

/* ── desenho ── */

function _skeleton() {
  const page = el('main', { class: 'page', 'aria-busy': 'true' });
  const stack = el('section', { class: 'stack' });
  stack.appendChild(el('h1', { class: 'visually-hidden', text: 'Quadro' }));
  stack.appendChild(el('div', { class: 'skel', style: 'height: 28px; width: 200px' }));
  const board = el('div', { class: 'board' });
  for (const n of [3, 1, 2, 1, 2]) {
    const col = el('div', { class: 'col' });
    col.appendChild(el('div', { class: 'skel', style: 'height: 22px; width: 60%' }));
    for (let i = 0; i < n; i += 1) col.appendChild(el('div', { class: 'skel', style: 'height: 120px' }));
    board.appendChild(col);
  }
  stack.appendChild(board);
  page.appendChild(stack);
  return page;
}

function _failure(message) {
  const page = el('main', { class: 'page mid' });
  const box = el('div', { class: 'empty' });
  box.appendChild(el('h1', { text: 'Não foi possível carregar o quadro' }));
  box.appendChild(el('p', { text: message || 'Tentando de novo sozinho em alguns segundos.' }));
  const retry = el('button', { type: 'button', class: 'btn main big', text: 'Tentar de novo' });
  retry.addEventListener('click', () => _start());
  box.appendChild(retry);
  page.appendChild(box);
  return page;
}

function _repoSelect() {
  const label = el('label', { class: 'row' }, el('span', { class: 'sub', text: 'Repositório' }));
  const select = el('select', { 'aria-label': 'Filtrar por repositório' });
  select.appendChild(el('option', { value: '', text: `Todos (${_total})` }));
  for (const repo of _repos) {
    select.appendChild(el('option', {
      value: String(repo.id),
      text: `${repo.full_name} (${repo.task_count ?? 0})`,
    }));
  }
  select.value = _selected === null ? '' : String(_selected);
  select.addEventListener('change', () => {
    selectRepo(select.value === '' ? null : select.value);
    refreshTopbar();
    _render();
    if (_selected !== null) _loadRepoRuns(_selected);
  });
  label.appendChild(select);
  return label;
}

function _lastSyncText(repo) {
  const at = Number(repo.last_sync_at);
  if (!repo.last_sync_at || !Number.isFinite(at)) return 'Nenhuma busca ainda';
  const when = new Date(at * 1000).toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' });
  return `Última busca: ${when}`;
}

async function _syncNow(repo, button) {
  _syncing = true;
  button.disabled = true;
  button.textContent = 'Buscando...';
  try {
    const { imported } = await syncRepo(repo.id);
    showToast(imported > 0
      ? `${imported} issue(s) nova(s) trazida(s) para A fazer`
      : 'Nenhuma issue nova no GitHub');
  } catch (err) {
    showToast(err.message);
  } finally {
    _syncing = false;
    await _reloadRepos();
    if (_selected === repo.id) _loadRepoRuns(repo.id);
  }
}

function _repoStrip(repo) {
  const box = el('div', { class: 'box row between' });
  const info = el('div', { class: 'stack tight' });
  info.appendChild(el('span', {
    text: `Branch base ${repo.base_branch || 'main'}.`
      + (repo.sync_issues ? ' Issues novas chegam sozinhas ao quadro.' : ' A busca de issues está desligada.'),
  }));
  info.appendChild(el('span', { class: 'small', text: _lastSyncText(repo) }));
  if (repo.last_sync_error) {
    info.appendChild(el('span', {
      class: 'small bad',
      text: `A última busca falhou: ${repo.last_sync_error}`,
    }));
  }
  const actions = el('div', { class: 'row' });
  const sync = el('button', {
    type: 'button',
    class: 'btn line',
    'data-focus-key': 'sync',
    text: _syncing ? 'Buscando...' : 'Buscar issues agora',
    disabled: _syncing || undefined,
  });
  sync.addEventListener('click', () => _syncNow(repo, sync));
  actions.appendChild(sync);
  actions.appendChild(el('a', {
    class: 'btn text',
    href: `#/repositorios/${repo.id}/editar`,
    text: 'Editar repositório',
  }));
  box.append(info, actions);
  return box;
}

/** Coluna Concluídas: a lista compacta e o botão 'Ver todas as N'. */
function _paintDone(col, runs) {
  let wrap = col.querySelector('.done-wrap');
  if (!wrap) {
    wrap = el('div', { class: 'done-wrap' }, el('ul', { class: 'done' }));
    col.insertBefore(wrap, col.querySelector('.hint'));
  }
  const shown = _doneAll ? runs : runs.slice(0, DONE_PREVIEW);
  reconcile(wrap.querySelector('.done'), shown, {
    key: _key, render: renderDoneItem, signature: doneSignature,
  });
  let button = wrap.querySelector('.link');
  if (runs.length <= DONE_PREVIEW) {
    if (button) button.remove();
    return;
  }
  if (!button) {
    button = el('button', { type: 'button', class: 'link', 'data-focus-key': 'more' });
    button.addEventListener('click', () => {
      _doneAll = !_doneAll;
      _paint();
      const again = col.querySelector('[data-focus-key="more"]');
      if (again) again.focus({ preventScroll: true });
    });
    wrap.appendChild(button);
  }
  button.textContent = _doneAll ? 'Mostrar menos' : `Ver todas as ${runs.length}`;
  button.setAttribute('aria-expanded', String(_doneAll));
}

function _render() {
  _root.textContent = '';
  _columns = {};
  _counts = {};

  if (!_loaded) {
    _root.appendChild(_skeleton());
    return;
  }
  if (shouldShowFirstUse({ health: _health, total: _total })) {
    const page = el('main', { class: 'page mid' });
    renderFirstUse(page, { health: _health, repos: _repos, total: _total, kinds: _kinds });
    _root.appendChild(page);
    return;
  }

  const repo = _selected === null ? null : _repo(_selected);
  const page = el('main', { class: 'page' });
  const stack = el('section', { class: 'stack' });
  stack.appendChild(el('div', { class: 'row between' },
    el('h1', { text: repo ? `Tarefas de ${repo.full_name}` : 'Todas as tarefas' }),
    _repoSelect()));
  if (repo) stack.appendChild(_repoStrip(repo));

  const board = el('div', { class: 'board' });
  for (const column of COLUMNS) {
    const col = el('div', { class: 'col', id: `col-${column.id}` });
    const count = el('span', { text: '0' });
    col.appendChild(el('h3', {}, document.createTextNode(column.title), count));
    const body = column.id === 'concluidas' ? null : el('div', { class: 'cards' });
    if (body) col.appendChild(body);
    col.appendChild(el('p', { class: 'hint', text: column.empty }));
    board.appendChild(col);
    _columns[column.id] = body;
    _counts[column.id] = count;
  }
  stack.appendChild(board);
  page.appendChild(stack);
  _root.appendChild(page);
  _paint();
}

function _paint() {
  if (!_root || !_columns) return;
  const byColumn = new Map(COLUMNS.map((column) => [column.id, []]));
  for (const run of _visible()) {
    const list = byColumn.get(columnOf(run));
    if (list) list.push(run);
  }
  for (const column of COLUMNS) {
    const runs = byColumn.get(column.id) || [];
    const col = _root.querySelector(`#col-${column.id}`);
    if (!col) continue;
    if (column.id === 'concluidas') {
      runs.sort(_byEnded);
      _paintDone(col, runs);
    } else {
      runs.sort(_byNewest);
      reconcile(_columns[column.id], runs, {
        key: _key, render: renderCard, signature: cardSignature,
      });
    }
    _counts[column.id].textContent = String(runs.length);
    col.classList.toggle('is-empty', runs.length === 0);
    const hint = col.querySelector('.hint');
    if (hint) hint.hidden = runs.length > 0;
  }
}

async function _start() {
  clearTimeout(_retryTimer);
  if (_root) _render();
  try {
    await _load();
    if (_root) _render();
  } catch (err) {
    console.error('Falha ao carregar o quadro:', err);
    if (_root) {
      _root.textContent = '';
      _root.appendChild(_failure(err.message));
    }
    _retryTimer = setTimeout(_start, RETRY_MS);
  }
}

export const boardScreen = {
  mount(root) {
    init();
    _root = root;
    _selected = _selected === null ? _readStored() : _selected;
    document.title = 'Quadro · Esteira Agêntica';
    if (_loaded) _render();
    else _start();
  },
  unmount() {
    clearTimeout(_retryTimer);
    _root = null;
    _columns = null;
  },
  tick() {
    // Os tempos são atualizados pelo relógio global (data-elapsed-start).
  },
};

/** Recarrega o quadro na próxima montagem (usado quando a conexão do SSE volta). */
export function invalidateBoard() {
  _loaded = false;
  if (_root) _start();
}
