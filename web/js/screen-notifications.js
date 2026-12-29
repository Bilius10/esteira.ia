/**
 * Tela Notificações (rota ``#/notificacoes``): tudo que espera por você, da espera mais antiga
 * para a mais nova, com a ação de cada caso. Não existe 'marcar como lida': o aviso some
 * quando a tarefa deixa de esperar. A atualização ao vivo não tira o foco nem move a rolagem.
 */
import * as attention from './attention.js';
import { attentionText, runRepoName } from './phases.js';
import { el, formatAgo, reconcile } from './utils.js';

const ACTIONS = {
  plan: { label: 'Ver o plano', hash: (id) => `#/tarefas/${id}?abrir=plano`, cls: 'gold' },
  budget: { label: 'Decidir', hash: (id) => `#/tarefas/${id}?abrir=teto`, cls: 'gold' },
  review: { label: 'Revisar', hash: (id) => `#/tarefas/${id}`, cls: 'gold' },
  error: { label: 'Ver o erro', hash: (id) => `#/tarefas/${id}`, cls: 'risk' },
};

let _root = null;
let _list = null;
let _unsubscribe = null;
let _failed = null;

function _key(item) {
  return String(item.task_id || item.id || '');
}

function _signature(item) {
  const a = item.attention || {};
  return [a.kind || '', a.since || '', item.title || '', item.failed_step || ''].join('|');
}

function _row(item) {
  const taskId = _key(item);
  const reason = attentionText(item) || { kind: '', text: 'Esperando por você' };
  const action = ACTIONS[reason.kind] || ACTIONS.review;
  const repo = runRepoName(item);
  const since = (item.attention && item.attention.since) || 0;

  const main = el('div', { class: 'main-txt' });
  main.appendChild(el('b', { text: item.title || 'Tarefa' }));
  main.appendChild(el('span', {
    class: `why${reason.kind === 'error' ? ' bad' : ''}`,
    text: reason.text,
  }));
  main.appendChild(el('span', {
    class: 'small',
    'data-ago': since || null,
    text: [repo, formatAgo(since)].filter(Boolean).join(', '),
    'data-ago-prefix': repo || null,
  }));
  return el('li', {}, main, el('a', {
    class: `btn ${action.cls}`,
    href: action.hash(taskId),
    'data-focus-key': 'action',
    text: action.label,
  }));
}

function _empty() {
  const box = el('div', { class: 'empty' });
  box.appendChild(el('h1', { text: 'Nada esperando por você' }));
  box.appendChild(el('p', {
    text: 'Quando uma tarefa precisar de aprovação, revisão ou decisão, o aviso aparece aqui'
      + ' e o número aparece no sino.',
  }));
  box.appendChild(el('a', { class: 'btn line big', href: '#/', text: 'Ir para o quadro' }));
  return box;
}

function _render() {
  if (!_root) return;
  const items = attention.list();
  const hasList = Boolean(_list && _list.isConnected);
  if (_failed) {
    _root.textContent = '';
    const page = el('main', { class: 'page mid' });
    const box = el('div', { class: 'empty' });
    box.appendChild(el('h1', { text: 'Não foi possível carregar as notificações' }));
    box.appendChild(el('p', { text: _failed }));
    const retry = el('button', { type: 'button', class: 'btn main big', text: 'Tentar de novo' });
    retry.addEventListener('click', () => _load());
    box.appendChild(retry);
    page.appendChild(box);
    _root.appendChild(page);
    _list = null;
    return;
  }
  if (!items.length) {
    _root.textContent = '';
    const page = el('main', { class: 'page mid' });
    page.appendChild(_empty());
    _root.appendChild(page);
    _list = null;
    return;
  }
  if (!hasList) {
    _root.textContent = '';
    const page = el('main', { class: 'page mid' });
    const head = el('div', { class: 'stack tight' });
    head.appendChild(el('h1', { text: 'Notificações' }));
    head.appendChild(el('p', {
      class: 'sub',
      text: `${items.length} ${items.length === 1 ? 'tarefa espera' : 'tarefas esperam'} por você.`
        + ' Cada aviso some quando você resolve.',
    }));
    page.appendChild(head);
    _list = el('ul', { class: 'rows' });
    page.appendChild(_list);
    _root.appendChild(page);
  } else {
    const sub = _root.querySelector('.sub');
    if (sub) {
      sub.textContent = `${items.length} ${items.length === 1 ? 'tarefa espera' : 'tarefas esperam'} por você.`
        + ' Cada aviso some quando você resolve.';
    }
  }
  reconcile(_list, items, { key: _key, render: _row, signature: _signature });
}

async function _load() {
  _failed = null;
  try {
    await attention.load();
  } catch (err) {
    _failed = err.message;
  }
  _render();
}

export const notificationsScreen = {
  mount(root) {
    _root = root;
    _list = null;
    document.title = 'Notificações · Esteira Agêntica';
    _render();
    _load();
    _unsubscribe = attention.subscribe(_render);
  },
  unmount() {
    if (_unsubscribe) _unsubscribe();
    _unsubscribe = null;
    _root = null;
    _list = null;
  },
};
