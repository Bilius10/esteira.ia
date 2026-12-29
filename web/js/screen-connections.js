/**
 * Tela Conexões (rota ``#/conexoes``): a lista com a situação do último teste e as ações de
 * cada conexão. As que falharam aparecem primeiro. A chave nunca aparece: só o final dela.
 *
 * Remover pede confirmação; quando o servidor recusa (409), a própria linha mostra a mensagem
 * dele e, se o erro trouxer repositórios, a lista 'Usada por' com links para cada um.
 */
import * as api from './api.js';
import { confirmAction } from './confirm-modal.js';
import { MODES, MODE_ORDER, compactMessage, metaText, stateOf } from './connection-meta.js';
import { el, showToast } from './utils.js';

let _root = null;
let _kinds = [];
let _connections = [];

function _kindMeta(kind) {
  return _kinds.find((item) => item.kind === kind) || null;
}

function _actions(conn, item) {
  const actions = el('div', { class: 'row' });
  const test = el('button', {
    type: 'button',
    class: 'btn line',
    'data-focus-key': `test:${conn.id}`,
    'aria-label': `Testar ${conn.name}`,
    text: 'Testar',
  });
  test.addEventListener('click', async () => {
    test.disabled = true;
    test.textContent = 'Testando...';
    try {
      const result = await api.testConnection(conn.id);
      const updated = result.connection || conn;
      _connections = _connections.map((item2) => (item2.id === conn.id ? updated : item2));
      showToast(result.ok
        ? compactMessage(result.message || 'Funcionando')
        : (result.message || 'Falha ao testar a conexão.'));
      _paint();
    } catch (err) {
      showToast(err.message);
      test.disabled = false;
      test.textContent = 'Testar';
    }
  });
  const remove = el('button', {
    type: 'button',
    class: 'btn text',
    'aria-label': `Remover ${conn.name}`,
    text: 'Remover',
  });
  remove.addEventListener('click', () => _remove(conn, item));
  actions.append(
    test,
    el('a', { class: 'btn', href: `#/conexoes/${encodeURIComponent(conn.id)}/editar`, text: 'Editar' }),
    remove,
  );
  return actions;
}

async function _remove(conn, item) {
  const ok = await confirmAction({
    title: 'Remover esta conexão?',
    text: `Remover ${conn.name}? A chave salva também é apagada.`,
    confirmLabel: 'Remover conexão',
    tone: 'risk',
  });
  if (!ok) return;
  try {
    await api.deleteConnection(conn.id);
    showToast('Conexão removida');
    _load();
  } catch (err) {
    const box = el('div', { class: 'in-use' });
    box.appendChild(el('p', { class: 'why bad', role: 'alert', text: err.message }));
    if (Array.isArray(err.repos) && err.repos.length) {
      const list = el('ul');
      for (const repo of err.repos) {
        list.appendChild(el('li', {},
          el('a', { href: `#/repositorios/${repo.id}/editar`, text: repo.name })));
      }
      box.appendChild(el('div', { class: 'stack tight' },
        el('span', { class: 'small', text: 'Usada por:' }), list));
    }
    const previous = item.querySelector('.in-use');
    if (previous) previous.remove();
    item.appendChild(box);
  }
}

function _item(conn) {
  const state = stateOf(conn, _kindMeta(conn.kind));
  const item = el('li', {});
  const info = el('div', { class: 'main-txt' });
  info.appendChild(el('b', { text: conn.name }));
  info.appendChild(el('span', { class: 'small', text: metaText(conn, _kindMeta(conn.kind)) }));
  info.appendChild(el('span', {
    class: `why${state.cls === 'err' ? ' bad' : state.cls === 'ok' ? ' good' : ''}`,
    text: state.text,
  }));
  item.append(info, _actions(conn, item));
  return item;
}

function _ways() {
  const ways = el('div', { class: 'ways' });
  for (const mode of MODE_ORDER) {
    const labels = _kinds.filter((kind) => kind.mode === mode).map((kind) => kind.label);
    if (!labels.length) continue;
    const link = el('a', { href: `#/conexoes/nova?modo=${mode}` });
    link.appendChild(el('b', { text: MODES[mode].title }));
    link.appendChild(document.createTextNode(`${labels.join(', ')} · ${MODES[mode].hint}`));
    ways.appendChild(link);
  }
  return ways;
}

function _paint() {
  _root.textContent = '';
  const page = el('main', { class: 'page mid' });
  const head = el('div', { class: 'row between' });
  head.appendChild(el('h1', { text: 'Conexões' }));
  head.appendChild(el('a', { class: 'btn main', href: '#/conexoes/nova', text: 'Nova conexão' }));
  page.appendChild(head);

  if (!_connections.length) {
    const box = el('div', { class: 'empty' });
    box.appendChild(el('h2', { text: 'Nenhuma conexão cadastrada' }));
    box.appendChild(el('p', {
      text: 'A esteira trabalha com o modelo que você escolher. Dá para ter várias conexões e'
        + ' escolher uma em cada tarefa.',
    }));
    box.appendChild(_ways());
    page.appendChild(box);
    _root.appendChild(page);
    return;
  }
  const failing = _connections.filter((conn) => conn.last_test && conn.last_test.ok === false);
  const rest = _connections.filter((conn) => !(conn.last_test && conn.last_test.ok === false));
  const list = el('ul', { class: 'rows' });
  for (const conn of [...failing, ...rest]) list.appendChild(_item(conn));
  page.appendChild(list);
  _root.appendChild(page);
}

async function _load() {
  try {
    const [{ kinds }, { connections }] = await Promise.all([
      api.fetchConnectionKinds().catch(() => ({ kinds: [] })),
      api.fetchConnections(),
    ]);
    if (!_root) return;
    _kinds = kinds || [];
    _connections = connections || [];
    _paint();
  } catch (err) {
    if (!_root) return;
    _root.textContent = '';
    const page = el('main', { class: 'page mid' });
    const box = el('div', { class: 'empty' });
    box.appendChild(el('h1', { text: 'Não foi possível carregar as conexões' }));
    box.appendChild(el('p', { text: err.message }));
    const retry = el('button', { type: 'button', class: 'btn main big', text: 'Tentar de novo' });
    retry.addEventListener('click', () => _load());
    box.appendChild(retry);
    page.appendChild(box);
    _root.appendChild(page);
  }
}

export const connectionsScreen = {
  mount(root) {
    _root = root;
    document.title = 'Conexões · Esteira Agêntica';
    const page = el('main', { class: 'page mid' });
    page.appendChild(el('h1', { text: 'Conexões' }));
    page.appendChild(el('div', { class: 'skel', style: 'height: 80px' }));
    root.appendChild(page);
    _load();
  },
  unmount() {
    _root = null;
  },
};
