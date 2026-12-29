/**
 * Quem espera pelo usuário: a mesma lista para o sino do topo e para a tela de Notificações.
 *
 * A lista chega uma vez em ``load()`` (``GET /api/notifications``) e depois acompanha os
 * eventos do quadro: cada ``run_updated`` grava ou apaga o item conforme ``run.attention``, e
 * ``run_deleted`` apaga. Não existe "marcar como lida": o aviso some quando a tarefa deixa de
 * esperar. É um módulo de dados, sem tela.
 */
import { fetchNotifications } from './api.js';

const _items = new Map();
const _subs = new Set();

function _key(run) {
  return String(run.task_id || run.id || '');
}

function _changed() {
  for (const fn of Array.from(_subs)) {
    try {
      fn();
    } catch (err) {
      console.error(err);
    }
  }
}

/** Lê a lista do servidor. Devolve ``true`` quando deu certo. */
export async function load() {
  const { notifications } = await fetchNotifications();
  _items.clear();
  for (const item of notifications || []) _items.set(_key(item), item);
  _changed();
  return true;
}

/** Grava ou apaga o item da tarefa conforme ela espera ou não pelo usuário. */
export function apply(run) {
  if (!run) return;
  const key = _key(run);
  if (!key) return;
  const before = _items.size;
  const previous = _items.get(key);
  if (run.attention) _items.set(key, { ...previous, ...run });
  else _items.delete(key);
  const after = _items.size;
  if (before !== after || (run.attention && previous !== _items.get(key))) _changed();
}

/** Tira a tarefa da lista (ela foi excluída). */
export function remove(taskId) {
  if (_items.delete(String(taskId))) _changed();
}

/** Os itens, da espera mais antiga para a mais nova. */
export function list() {
  return Array.from(_items.values()).sort((a, b) => {
    const sa = (a.attention && a.attention.since) || 0;
    const sb = (b.attention && b.attention.since) || 0;
    if (sa !== sb) return sa - sb;
    return _key(a).localeCompare(_key(b));
  });
}

/** Quantas tarefas esperam pelo usuário. */
export function count() {
  return _items.size;
}

/** Avisa quando a lista muda. Devolve a função que cancela a inscrição. */
export function subscribe(fn) {
  _subs.add(fn);
  return () => _subs.delete(fn);
}
