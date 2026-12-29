/**
 * Tela Repositórios (rota ``#/repositorios``): a lista com a situação da busca de issues e as
 * ações de cada um. Os que falharam na última busca aparecem primeiro.
 */
import { fetchRepos, syncRepo } from './api.js';
import { navigate } from './router.js';
import { selectRepo } from './screen-board.js';
import { onBoardEvent } from './sse.js';
import { refreshTopbar } from './topbar.js';
import { el, formatAgo, showToast } from './utils.js';

let _root = null;
let _list = null;
let _unsubscribe = null;

function _tarefas(n) {
  return `${n} ${n === 1 ? 'tarefa' : 'tarefas'}`;
}

function _syncText(repo) {
  if (repo.last_sync_error) return { text: `A última busca falhou: ${repo.last_sync_error}`, bad: true };
  if (repo.last_sync_at) {
    return { text: `Última busca ${formatAgo(repo.last_sync_at)}`, bad: false };
  }
  return { text: repo.sync_issues ? 'Busca automática ligada, ainda sem busca' : 'Busca automática desligada', bad: false };
}

function _item(repo) {
  const info = el('div', { class: 'main-txt' });
  info.appendChild(el('b', { text: repo.full_name }));
  info.appendChild(el('span', {
    class: 'small',
    text: `Branch base ${repo.base_branch || 'main'} · ${_tarefas(repo.task_count ?? 0)}`,
  }));
  const sync = _syncText(repo);
  info.appendChild(el('span', { class: `why${sync.bad ? ' bad' : ''}`, text: sync.text }));

  const actions = el('div', { class: 'row' });
  const button = el('button', {
    type: 'button',
    class: 'btn line',
    'data-focus-key': `sync:${repo.id}`,
    'aria-label': `Buscar issues de ${repo.full_name}`,
    text: 'Buscar issues agora',
  });
  button.addEventListener('click', async () => {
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
      button.disabled = false;
      button.textContent = 'Buscar issues agora';
      _load();
    }
  });
  const see = el('button', {
    type: 'button',
    class: 'btn text',
    'aria-label': `Ver as tarefas de ${repo.full_name}`,
    text: 'Ver tarefas',
  });
  see.addEventListener('click', () => {
    selectRepo(repo.id);
    refreshTopbar();
    navigate('#/');
  });
  actions.append(
    button,
    el('a', { class: 'btn', href: `#/repositorios/${repo.id}/editar`, text: 'Editar' }),
    see,
  );
  return el('li', {}, info, actions);
}

function _paint(repos) {
  _root.textContent = '';
  const page = el('main', { class: 'page mid' });
  const head = el('div', { class: 'row between' });
  head.appendChild(el('h1', { text: 'Repositórios' }));
  head.appendChild(el('a', { class: 'btn main', href: '#/repositorios/novo', text: 'Cadastrar repositório' }));
  page.appendChild(head);

  if (!repos.length) {
    const box = el('div', { class: 'empty' });
    box.appendChild(el('h2', { text: 'Nenhum repositório cadastrado' }));
    box.appendChild(el('p', {
      text: 'A esteira trabalha sobre um repositório do GitHub. Cadastre o primeiro para criar tarefas.',
    }));
    box.appendChild(el('a', { class: 'btn main big', href: '#/repositorios/novo', text: 'Cadastrar repositório' }));
    page.appendChild(box);
    _root.appendChild(page);
    _list = null;
    return;
  }
  const failing = repos.filter((repo) => repo.last_sync_error);
  const rest = repos.filter((repo) => !repo.last_sync_error);
  _list = el('ul', { class: 'rows' });
  for (const repo of [...failing, ...rest]) _list.appendChild(_item(repo));
  page.appendChild(_list);
  _root.appendChild(page);
}

async function _load() {
  try {
    const { repos } = await fetchRepos();
    if (!_root) return;
    _paint(repos || []);
  } catch (err) {
    if (!_root) return;
    _root.textContent = '';
    const page = el('main', { class: 'page mid' });
    const box = el('div', { class: 'empty' });
    box.appendChild(el('h1', { text: 'Não foi possível carregar os repositórios' }));
    box.appendChild(el('p', { text: err.message }));
    const retry = el('button', { type: 'button', class: 'btn main big', text: 'Tentar de novo' });
    retry.addEventListener('click', () => _load());
    box.appendChild(retry);
    page.appendChild(box);
    _root.appendChild(page);
  }
}

export const reposScreen = {
  mount(root) {
    _root = root;
    document.title = 'Repositórios · Esteira Agêntica';
    const page = el('main', { class: 'page mid' });
    page.appendChild(el('h1', { text: 'Repositórios' }));
    page.appendChild(el('div', { class: 'skel', style: 'height: 80px' }));
    root.appendChild(page);
    _load();
    _unsubscribe = onBoardEvent('repo_synced', () => _load());
  },
  unmount() {
    if (_unsubscribe) _unsubscribe();
    _unsubscribe = null;
    _root = null;
    _list = null;
  },
};
