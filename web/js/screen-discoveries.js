/**
 * Tela Descobertas (rota ``#/descobertas``): a lista com a situação de cada descoberta e a
 * ação de continuar, no mesmo visual da tela de Repositórios (``page mid`` + ``ul.rows``).
 *
 * Os eventos ``discovery_updated`` e ``discovery_deleted`` do quadro atualizam a linha sem
 * recarregar a tela, e a pintura passa sempre por ``reconcile`` para não perder o foco.
 */
import * as api from './api.js';
import { onBoardEvent } from './sse.js';
import { el, reconcile } from './utils.js';

// Status em que a descoberta está parada esperando uma pessoa e os da fase de PRD. Fonte:
// ``WAITING_STATUSES`` e a máquina de estados de app/processes/discoveries.py.
const WAITING = ['prd_entrevista', 'prd_revisao', 'adr_entrevista', 'adr_revisao'];
const PRD_STATUSES = ['prd_entrevista', 'prd_revisao'];
const ADR_STATUSES = ['adr_entrevista', 'adr_revisao'];

let _root = null;
let _list = null;
let _unsubscribe = [];
let _items = [];

/** A linha de situação da descoberta: o texto e se ela espera por você (amarelo). */
function _situation(d) {
  const status = String(d.status || '');
  let text;
  if (status === 'rascunho') text = 'rascunho, ainda não começou';
  else if (PRD_STATUSES.includes(status)) text = `PRD ${Math.round((d.prd_coverage || 0) * 100)}%`;
  else if (status === 'adr_revisao') text = 'PRD e ADR para revisar';
  else if (ADR_STATUSES.includes(status)) text = 'ADR';
  else if (status === 'quebra') text = 'Quebra';
  else if (status === 'concluida') text = 'concluída';
  else if (status === 'abandonada') text = 'abandonada';
  else text = status;
  const waiting = WAITING.includes(status);
  return { text: waiting ? `${text} · esperando por você` : text, waiting };
}

function _item(d) {
  const info = el('div', { class: 'main-txt' });
  info.appendChild(el('b', { text: d.title || 'Sem título' }));
  const situation = _situation(d);
  info.appendChild(el('span', { class: situation.waiting ? 'why' : 'small', text: situation.text }));

  // Cada fase — e cada status da fase 2 — tem a sua tela: 'adr_revisao' abre a revisão dos
  // documentos, 'adr_entrevista' abre o ADR, 'quebra' abre a quebra em tarefas (fase 3) e o
  // resto cai na tela do PRD (fase 1).
  const status = String(d.status || '');
  let href = `#/descobertas/${d.id}`;
  if (status === 'adr_revisao') href = `#/descobertas/${d.id}/documentos`;
  else if (status === 'adr_entrevista') href = `#/descobertas/${d.id}/adr`;
  else if (status === 'quebra') href = `#/descobertas/${d.id}/quebra`;
  // Uma ação só por linha, e sem ``.btn.main``: o único botão cheio da área é o do topo.
  const open = el('a', {
    class: 'btn',
    href,
    'data-focus-key': `open:${d.id}`,
    'aria-label': `Continuar a descoberta ${d.title || ''}`.trim(),
    text: 'Continuar',
  });
  return el('li', {}, info, open);
}

// O botão do topo só aparece com a lista cheia: no estado vazio o da caixa já é a
// chamada da tela, e dois botões iguais na mesma dobra competem entre si.
function _head(withButton) {
  const head = el('div', { class: 'row between' });
  head.appendChild(el('h1', { text: 'Descobertas' }));
  if (withButton) {
    head.appendChild(el('a', { class: 'btn main', href: '#/descobertas/nova', text: 'Nova descoberta' }));
  }
  return head;
}

function _fill(items) {
  reconcile(_list, items, {
    key: (d) => d.id,
    render: _item,
    signature: (d) => `${d.status}|${d.prd_coverage}|${d.updated_at}`,
  });
}

function _paint(items) {
  _items = items;
  // Depois da primeira pintura, só a lista muda: o resto da página fica de pé.
  if (_list && items.length && _root.contains(_list)) {
    _fill(items);
    return;
  }
  _root.textContent = '';
  const page = el('main', { class: 'page mid' });
  page.appendChild(_head(items.length > 0));

  if (!items.length) {
    _list = null;
    const box = el('div', { class: 'empty' });
    box.appendChild(el('h2', { text: 'Nenhuma descoberta ainda' }));
    box.appendChild(el('p', {
      text: 'Uma descoberta começa de uma ideia vaga: o Produto pergunta o que falta antes de virar tarefa.',
    }));
    box.appendChild(el('a', { class: 'btn main big', href: '#/descobertas/nova', text: 'Nova descoberta' }));
    page.appendChild(box);
    _root.appendChild(page);
    return;
  }
  _list = el('ul', { class: 'rows' });
  _fill(items);
  page.appendChild(_list);
  _root.appendChild(page);
}

function _paintError(message) {
  _root.textContent = '';
  _list = null;
  const page = el('main', { class: 'page mid' });
  const box = el('div', { class: 'empty' });
  box.appendChild(el('h1', { text: 'Não foi possível carregar as descobertas' }));
  box.appendChild(el('p', { text: message }));
  const retry = el('button', { type: 'button', class: 'btn main big', text: 'Tentar de novo' });
  retry.addEventListener('click', () => _load());
  box.appendChild(retry);
  page.appendChild(box);
  _root.appendChild(page);
}

async function _load() {
  try {
    const { discoveries } = await api.fetchDiscoveries({ limit: 50 });
    if (!_root) return;
    _paint(discoveries || []);
  } catch (err) {
    if (!_root) return;
    _paintError(err.message);
  }
}

export const discoveriesScreen = {
  mount(root) {
    _root = root;
    _items = [];
    _list = null;
    document.title = 'Descobertas · Esteira.IA';
    const page = el('main', { class: 'page mid' });
    page.appendChild(_head(false));   // carregando: ainda não se sabe se a lista tem item
    page.appendChild(el('div', { class: 'skel', style: 'height: 80px' }));
    root.appendChild(page);
    _load();
    _unsubscribe = [
      onBoardEvent('discovery_updated', ({ discovery }) => {
        if (!_root || !discovery) return;
        const index = _items.findIndex((d) => String(d.id) === String(discovery.id));
        if (index < 0) {
          // Descoberta que ainda não está na lista (recém-criada): busca a lista de novo.
          _load();
          return;
        }
        const items = _items.slice();
        items[index] = { ...items[index], ...discovery };
        _paint(items);
      }),
      onBoardEvent('discovery_deleted', ({ discovery_id: discoveryId }) => {
        if (!_root) return;
        _paint(_items.filter((d) => String(d.id) !== String(discoveryId)));
      }),
    ];
  },
  unmount() {
    for (const off of _unsubscribe) off();
    _unsubscribe = [];
    _root = null;
    _list = null;
    _items = [];
  },
};
