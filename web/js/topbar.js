/**
 * Topo fixo, igual em todas as telas: logo, navegação (Quadro, Repositórios, Conexões e
 * Descobertas), o
 * sino com o número de tarefas esperando e o botão 'Nova tarefa'.
 */
import * as attention from './attention.js';
import { currentRoute, onRouteChange } from './router.js';
import { el } from './utils.js';

const LINKS = [
  { hash: '#/', label: 'Quadro', match: (pattern) => pattern === '#/' },
  { hash: '#/repositorios', label: 'Repositórios', match: (pattern) => pattern.startsWith('#/repositorios') },
  { hash: '#/conexoes', label: 'Conexões', match: (pattern) => pattern.startsWith('#/conexoes') },
  { hash: '#/descobertas', label: 'Descobertas', match: (pattern) => pattern.startsWith('#/descobertas') },
];

const BELL_PATH = 'M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9M13.7 21a2 2 0 0 1-3.4 0';

let _root = null;
let _bell = null;
let _badge = null;
let _newTask = null;
let _repoOf = () => null;

function _icon(path, size = 20) {
  return `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none"`
    + ` stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">`
    + `<path d="${path}"></path></svg>`;
}

function _applyRoute() {
  const route = currentRoute();
  const pattern = (route && route.pattern) || '#/';
  for (const link of _root.querySelectorAll('.nav a')) {
    const active = link.dataset.match === 'exact' ? pattern === link.getAttribute('href')
      : pattern.startsWith(link.dataset.prefix || '#/');
    if (active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  if (pattern === '#/notificacoes') _bell.setAttribute('aria-current', 'page');
  else _bell.removeAttribute('aria-current');
  const repoId = _repoOf();
  _newTask.setAttribute('href', repoId ? `#/tarefas/nova?repo=${encodeURIComponent(repoId)}` : '#/tarefas/nova');
}

function _applyCount() {
  const n = attention.count();
  _badge.textContent = n ? String(n) : '';
  _badge.hidden = !n;
  _bell.setAttribute('aria-label', n ? `Notificações, ${n} pendentes` : 'Notificações');
}

/**
 * Monta o topo em ``root``. ``repoOf`` devolve o repositório escolhido no quadro, para que
 * 'Nova tarefa' já venha com ele.
 */
export function renderTopbar(root, { repoOf = () => null } = {}) {
  _root = root;
  _repoOf = repoOf;
  root.textContent = '';
  root.appendChild(el('a', { class: 'logo', href: '#/', text: 'Esteira Agêntica' }));

  const nav = el('nav', { class: 'nav', 'aria-label': 'Principal' });
  for (const link of LINKS) {
    nav.appendChild(el('a', {
      href: link.hash,
      text: link.label,
      'data-match': link.hash === '#/' ? 'exact' : 'prefix',
      'data-prefix': link.hash,
    }));
  }
  root.appendChild(nav);

  _bell = el('a', { class: 'bell', href: '#/notificacoes', html: _icon(BELL_PATH) });
  _bell.appendChild(el('span', { class: 'lbl', text: 'Notificações' }));
  _badge = el('span', { class: 'num-av', hidden: true });
  _bell.appendChild(_badge);

  _newTask = el('a', { class: 'btn main', href: '#/tarefas/nova', text: 'Nova tarefa' });
  root.appendChild(el('div', { class: 'acts' }, _bell, _newTask));

  attention.subscribe(_applyCount);
  onRouteChange(_applyRoute);
  _applyCount();
  _applyRoute();
}

/** Atualiza o destino de 'Nova tarefa' (o quadro chama ao trocar de repositório). */
export function refreshTopbar() {
  if (_root) _applyRoute();
}
