/**
 * Tela da QUEBRA EM TAREFAS (fase 3 da descoberta, rota ``#/descobertas/:id/quebra``).
 *
 * Esta tela atende só o status ``quebra``: em qualquer outro ela redireciona para a tela da
 * fase certa (``_syncRoute``). À esquerda, um cartão por tarefa de ``detail.tasks`` na ordem
 * de execução; à direita, o painel fixo com o que vai acontecer no cadastro, a chave 'Juntar
 * numa tarefa só' e o aviso de paralelismo.
 *
 * NADA é recalculado no cliente. Cada dado tem uma origem no servidor:
 *
 * * a **numeração**, a **dependência já validada** (``payload.depende_de``, que só aponta para
 *   tarefa anterior) e a **contagem de critérios** (``payload.criterios_total``) são o que
 *   ``app/processes/breakdown_rubric.py`` gravou — aqui elas são só exibidas;
 * * a **descrição** de cada tarefa é escrita pelo servidor; esta tela edita os campos de
 *   origem (título, contexto, o que fazer e os critérios), nunca o texto final;
 * * o **aviso de paralelismo** é montado a partir das dependências que o servidor deixou
 *   passar: nenhum corte, nenhum grafo e nenhuma regra de paralelismo são decididos aqui.
 *
 * A reordenação (arrastar **ou** os botões 'Subir'/'Descer', a alternativa por teclado) só
 * renumera a tela de forma **provisória**: quem renumera de verdade — e revalida as
 * dependências, zerando a que passou a apontar para a frente — é o servidor, no PUT.
 */
import * as api from './api.js';
import { confirmAction } from './confirm-modal.js';
import { navigate } from './router.js';
import { connectDiscoverySSE, disconnectDiscoverySSE } from './sse.js';
import { el, formatTokens, repoShortName, showToast } from './utils.js';

// O único status em que esta é a tela certa; em qualquer outro ela redireciona.
const QUEBRA_STATUS = 'quebra';

// Os tamanhos do contrato ``TaskSize`` (app/models.py). A lista existe só para o corpo do PUT
// nunca sair com um valor que o pydantic recuse: nenhum tamanho é decidido aqui.
const SIZES = ['pequena', 'media', 'grande'];
const DEFAULT_SIZE = 'media';

const RECONNECT_MS = 3000;

let _root = null;
let _id = null;
let _detail = null;
let _nodes = null;
let _busy = false;        // chamada ao servidor em voo (gerar / salvar / cadastrar)
let _leaving = false;
let _tasks = [];          // a lista de trabalho da tela, na ordem exibida
let _juntar = false;      // a chave 'juntar numa tarefa só'
let _dirty = false;       // edição (texto, marcação ou ordem) ainda não salva
let _editing = new Set(); // chaves dos cartões abertos em edição
let _dragKey = null;      // cartão sendo arrastado
let _seq = 0;             // gerador da chave local do cartão

/* ── leitura do detalhe ── */

/** Tamanho válido do contrato; qualquer outra coisa cai no padrão. */
function _size(value) {
  const size = String(value || '').toLowerCase();
  return SIZES.includes(size) ? size : DEFAULT_SIZE;
}

/**
 * A lista de trabalho a partir de ``detail.tasks``.
 *
 * Cada item carrega o ``payload`` que o servidor calculou (ordem, dependência validada e
 * ``criterios_total``) mais uma ``key`` local, estável enquanto a tela vive, que identifica o
 * cartão no arrasto, no foco e na edição.
 */
function _fromDetail(d) {
  return ((d || {}).tasks || []).map((row, index) => {
    const payload = (row || {}).payload || {};
    const criterios = Array.isArray(payload.criterios)
      ? payload.criterios.map((item) => String(item))
      : [];
    return {
      key: `t${++_seq}`,
      // A numeração e a dependência são as do SERVIDOR: a posição na tela só vira ordem nova
      // depois do PUT.
      ordem: Number(row.ordem) || index + 1,
      titulo: String(payload.titulo || ''),
      contexto: String(payload.contexto || ''),
      o_que_fazer: String(payload.o_que_fazer || ''),
      criterios,
      criterios_total: Number(payload.criterios_total) || 0,
      depende_de: Number.isInteger(payload.depende_de) ? payload.depende_de : null,
      tamanho: _size(payload.tamanho),
      marcada: payload.marcada === undefined ? true : Boolean(payload.marcada),
      run_id: row.run_id || null,
    };
  });
}

/** O corpo de UMA tarefa no PUT: sem ``ordem`` e sem ``run_id`` — a posição é a ordem nova. */
function _toBody(task) {
  return {
    titulo: task.titulo,
    contexto: task.contexto,
    o_que_fazer: task.o_que_fazer,
    criterios: task.criterios,
    depende_de: task.depende_de,
    tamanho: _size(task.tamanho),
    marcada: Boolean(task.marcada),
  };
}

/** Quantas tarefas estão marcadas para entrar no backlog. */
function _countMarked() {
  return _tasks.filter((task) => task.marcada).length;
}

/**
 * O aviso de paralelismo, derivado das dependências JÁ VALIDADAS pelo servidor.
 *
 * Só lista os números das tarefas cujo ``depende_de`` sobreviveu à validação — nenhuma regra
 * de corte, de grafo ou de paralelismo é calculada aqui.
 */
function _parallelText() {
  const numbers = ((_detail || {}).tasks || [])
    .filter((row) => Number.isInteger(((row || {}).payload || {}).depende_de))
    .map((row, index) => Number(row.ordem) || index + 1);
  if (!numbers.length) return '';
  if (numbers.length === 1) {
    return `A tarefa ${numbers[0]} depende de outra tarefa da lista e só começa depois dela.`;
  }
  const text = `${numbers.slice(0, -1).join(', ')} e ${numbers[numbers.length - 1]}`;
  return `As tarefas ${text} dependem de outra tarefa da lista e só começam depois dela.`;
}

/* ── montagem da tela ── */

function _build(root) {
  const page = el('main', { class: 'page mid' });
  const heading = el('h1', { text: 'Quebra em tarefas' });
  const tokens = el('span', { class: 'small' });
  page.appendChild(el('div', { class: 'row between' }, heading, tokens));

  // ── migalhas das fases: só spans. As telas das fases 1 e 2 redirecionam de volta para cá
  // enquanto o status é 'quebra', então um link para elas só daria a volta.
  page.appendChild(el('nav', { class: 'disc-steps', 'aria-label': 'Fases da descoberta' },
    el('span', { text: 'Contexto ✓' }),
    el('span', { class: 'sep', text: '›' }),
    el('span', { text: 'PRD ✓' }),
    el('span', { class: 'sep', text: '›' }),
    el('span', { text: 'ADR ✓' }),
    el('span', { class: 'sep', text: '›' }),
    el('span', { class: 'on', 'aria-current': 'page', text: 'Quebra' }),
    el('span', { class: 'sep', text: '›' }),
    el('span', { class: 'next', text: 'Backlog' })));

  // ── lista das tarefas (à esquerda) ──
  const hint = el('p', { class: 'small', text: 'Na ordem de execução · arraste para reordenar ou use Subir e Descer.' });
  // O anúncio da posição nova para quem navega por teclado ou usa leitor de tela.
  const live = el('p', { class: 'disc-live', role: 'status', 'aria-live': 'polite' });
  const tasks = el('div', { class: 'disc-tasks' });

  const count = el('p', { class: 'small count' });
  const save = el('button', { type: 'button', class: 'btn', text: 'Salvar' });
  const register = el('button', { type: 'button', class: 'btn main', text: 'Cadastrar no backlog' });
  const foot = el('div', { class: 'disc-foot' }, count, save, register);
  const list = el('section', {}, hint, live, tasks, foot);

  // ── painel lateral (à direita) ──
  const facts = el('ul', { class: 'disc-facts' });
  const juntar = el('button', {
    type: 'button', class: 'disc-switch', 'aria-pressed': 'false',
  }, el('span', { class: 'knob', 'aria-hidden': 'true' }),
     el('span', { text: 'Juntar numa tarefa só' }));
  const parallel = el('p', { class: 'disc-par', hidden: true });
  const side = el('aside', { class: 'disc-side' },
    facts, el('div', { class: 'rule' }), juntar, parallel);

  page.appendChild(el('div', { class: 'disc-prd disc-quebra' }, list, side));
  root.appendChild(page);

  save.addEventListener('click', () => _runSave());
  register.addEventListener('click', () => _register());
  juntar.addEventListener('click', () => {
    _juntar = !_juntar;
    _touch();
    _paintSide();
  });

  _nodes = { heading, tokens, hint, live, tasks, count, save, register, facts, juntar, parallel };
}

/* ── cartão de uma tarefa ── */

function _tag(text, extra) {
  return el('span', { class: extra ? `tag ${extra}` : 'tag', text });
}

/** Os campos de origem da tarefa, abertos no próprio cartão. */
function _editBox(task, headingNode) {
  const base = `tarefa-${task.key}`;
  const titulo = el('input', { type: 'text', id: `${base}-titulo` });
  titulo.value = task.titulo;
  titulo.addEventListener('input', () => {
    task.titulo = titulo.value;
    headingNode.textContent = titulo.value;
    _touch();
    _paintSide();
  });

  const contexto = el('textarea', { id: `${base}-contexto`, rows: '3' });
  contexto.value = task.contexto;
  contexto.addEventListener('input', () => {
    task.contexto = contexto.value;
    _touch();
  });

  const fazer = el('textarea', { id: `${base}-fazer`, rows: '3' });
  fazer.value = task.o_que_fazer;
  fazer.addEventListener('input', () => {
    task.o_que_fazer = fazer.value;
    _touch();
  });

  // Um critério por linha: a contagem continua sendo a do servidor, recalculada no PUT.
  const criterios = el('textarea', { id: `${base}-criterios`, rows: '4' });
  criterios.value = task.criterios.join('\n');
  criterios.addEventListener('input', () => {
    task.criterios = criterios.value.split('\n')
      .map((line) => line.trim())
      .filter(Boolean);
    _touch();
  });

  const close = el('button', { type: 'button', class: 'btn', text: 'Fechar a edição' });
  close.addEventListener('click', () => {
    _editing.delete(task.key);
    _paintList();
  });

  return el('div', { class: 'disc-task-edit' },
    el('label', { class: 'key', for: `${base}-titulo`, text: 'Título' }), titulo,
    el('label', { class: 'key', for: `${base}-contexto`, text: 'Contexto' }), contexto,
    el('label', { class: 'key', for: `${base}-fazer`, text: 'O que fazer' }), fazer,
    el('label', { class: 'key', for: `${base}-criterios`, text: 'Pronto quando (um critério por linha)' }),
    criterios,
    el('p', { class: 'small', text: 'A descrição final é escrita pelo servidor a partir destes campos.' }),
    close);
}

function _taskCard(task, index) {
  const position = index + 1;
  const total = _tasks.length;
  const card = el('div', { class: 'disc-task', draggable: 'true' });
  if (!task.marcada) card.classList.add('off');
  card.dataset.key = task.key;

  const check = el('input', {
    type: 'checkbox',
    id: `marcar-${task.key}`,
    'aria-label': `Incluir no backlog a tarefa ${position}: ${task.titulo}`,
  });
  check.checked = task.marcada;
  check.disabled = _busy;
  check.addEventListener('change', () => {
    task.marcada = check.checked;
    card.classList.toggle('off', !check.checked);
    check.setAttribute('aria-label',
      `Incluir no backlog a tarefa ${position}: ${task.titulo}`);
    _touch();
    _paintSide();
    _paintFoot();
  });

  // A numeração visível é provisória: o servidor renumera 1..N ao salvar.
  const number = el('span', { class: 'num', 'aria-hidden': 'true', text: String(position) });
  const heading = el('h2', { text: task.titulo });

  const tags = el('div', { class: 'tags' });
  const branch = String((_detail || {}).base_branch || '').trim();
  if (branch) tags.appendChild(_tag(branch));
  // 'depende da N' só aparece com a dependência que o servidor VALIDOU (tarefa anterior).
  if (Number.isInteger(task.depende_de)) tags.appendChild(_tag(`depende da ${task.depende_de}`, 'dep'));
  tags.appendChild(_tag(task.criterios_total === 1 ? '1 critério' : `${task.criterios_total} critérios`));
  tags.appendChild(_tag(task.tamanho, 'n'));

  const main = el('div', { class: 'main' }, heading, tags);
  if (_editing.has(task.key)) main.appendChild(_editBox(task, heading));

  const up = el('button', {
    type: 'button', class: 'btn up',
    'aria-label': `Subir a tarefa ${position} de ${total}`,
    text: 'Subir',
  });
  const down = el('button', {
    type: 'button', class: 'btn down',
    'aria-label': `Descer a tarefa ${position} de ${total}`,
    text: 'Descer',
  });
  const edit = el('button', {
    type: 'button', class: 'btn edit',
    'aria-expanded': String(_editing.has(task.key)),
    text: 'Editar',
  });
  up.disabled = _busy || index === 0;
  down.disabled = _busy || index === total - 1;
  edit.disabled = _busy;
  up.addEventListener('click', () => _move(index, index - 1, '.up'));
  down.addEventListener('click', () => _move(index, index + 1, '.down'));
  edit.addEventListener('click', () => {
    if (_editing.has(task.key)) _editing.delete(task.key);
    else _editing.add(task.key);
    _paintList();
    _focusIn(task.key, '.edit');
  });

  card.append(check, number, main, el('div', { class: 'acts' }, up, down, edit));

  // ── arrastar: a alternativa por teclado acima é obrigatória e faz o mesmo ──
  card.addEventListener('dragstart', (event) => {
    _dragKey = task.key;
    card.classList.add('dragging');
    if (event.dataTransfer) {
      event.dataTransfer.effectAllowed = 'move';
      try {
        event.dataTransfer.setData('text/plain', task.key);
      } catch {
        // Navegador que não aceita o tipo: o arrasto segue pelo ``_dragKey``.
      }
    }
  });
  card.addEventListener('dragend', () => {
    _dragKey = null;
    card.classList.remove('dragging');
    card.classList.remove('over');
  });
  card.addEventListener('dragover', (event) => {
    if (!_dragKey || _dragKey === task.key) return;
    event.preventDefault();
    card.classList.add('over');
  });
  card.addEventListener('dragleave', () => card.classList.remove('over'));
  card.addEventListener('drop', (event) => {
    event.preventDefault();
    card.classList.remove('over');
    if (!_dragKey || _dragKey === task.key) return;
    const from = _tasks.findIndex((item) => item.key === _dragKey);
    _dragKey = null;
    if (from >= 0) _move(from, index, null);
  });
  return card;
}

/* ── pintura ── */

function _skeletons() {
  return [0, 1, 2].map(() => el('div', { class: 'skel', style: 'height: 76px' }));
}

/** O bloco de quando a quebra ainda não foi gerada. */
function _emptyBox() {
  const box = el('div', { class: 'disc-card' },
    el('h3', { text: 'A quebra ainda não foi gerada' }),
    el('p', {
      class: 'small',
      text: 'O agente de Quebra lê o PRD e o ADR aprovados e devolve as tarefas na ordem de '
        + 'execução. A numeração, a dependência e a contagem de critérios são do servidor.',
    }));
  const generate = el('button', { type: 'button', class: 'btn main', text: 'Gerar a quebra' });
  generate.disabled = _busy;
  generate.addEventListener('click', () => _generate());
  box.appendChild(el('div', { class: 'disc-acts' }, generate));
  return box;
}

function _paintHead() {
  if (!_nodes) return;
  const d = _detail || {};
  _nodes.heading.textContent = d.title ? `Quebra em tarefas · ${d.title}` : 'Quebra em tarefas';
  _nodes.tokens.textContent = `${formatTokens(d.tokens)} tokens`;
  _nodes.hint.hidden = _tasks.length < 2;
}

function _paintList() {
  if (!_nodes) return;
  if (_busy && !_tasks.length) {
    _nodes.tasks.replaceChildren(..._skeletons());
    return;
  }
  if (!_tasks.length) {
    _nodes.tasks.replaceChildren(_emptyBox());
    return;
  }
  _nodes.tasks.replaceChildren(..._tasks.map((task, index) => _taskCard(task, index)));
}

function _paintSide() {
  if (!_nodes) return;
  const marked = _countMarked();
  const total = marked || _tasks.length;
  _nodes.facts.replaceChildren(
    el('li', { text: `Título numerado: 1 de ${total || 1}` }),
    el('li', { text: 'PRD e ADR anexados' }),
    el('li', { text: 'Entram paradas no backlog' }));

  _nodes.juntar.setAttribute('aria-pressed', String(_juntar));
  _nodes.juntar.disabled = _busy || !_tasks.length;

  // O aviso vem das dependências que o servidor validou, nunca de um cálculo da tela.
  const warning = _parallelText();
  _nodes.parallel.hidden = !warning;
  _nodes.parallel.replaceChildren(
    el('b', { text: 'Não rodam em paralelo' }),
    el('span', { class: 'small', text: warning ? ` ${warning}` : '' }));
}

function _paintFoot() {
  if (!_nodes) return;
  const marked = _countMarked();
  _nodes.count.textContent = marked === 1 ? '1 marcada' : `${marked} marcadas`;
  _nodes.count.hidden = !_tasks.length;
  _nodes.save.hidden = !_tasks.length;
  _nodes.register.hidden = !_tasks.length;
  _nodes.save.disabled = _busy || !_tasks.length;
  _nodes.register.disabled = _busy || !marked;
}

function _paint() {
  if (!_nodes) return;
  _paintHead();
  _paintList();
  _paintSide();
  _paintFoot();
}

function _paintError(message) {
  _root.textContent = '';
  _nodes = null;
  const page = el('main', { class: 'page mid' });
  const box = el('div', { class: 'empty' });
  box.appendChild(el('h1', { text: 'Não foi possível abrir a descoberta' }));
  box.appendChild(el('p', { text: message }));
  const retry = el('button', { type: 'button', class: 'btn main big', text: 'Tentar de novo' });
  retry.addEventListener('click', () => {
    _root.textContent = '';
    _build(_root);
    _paint();
    _load();
  });
  box.appendChild(retry);
  box.appendChild(el('a', { class: 'btn', href: '#/descobertas', text: 'Voltar às descobertas' }));
  page.appendChild(box);
  _root.appendChild(page);
}

/* ── reordenação ── */

function _announce(text) {
  if (_nodes) _nodes.live.textContent = text;
}

/** Devolve o foco ao mesmo botão do cartão movido, depois da repintura. */
function _focusIn(key, selector) {
  if (!_nodes || !selector) return;
  const card = _nodes.tasks.querySelector(`[data-key="${CSS.escape(key)}"]`);
  const button = card ? card.querySelector(selector) : null;
  if (button && !button.disabled) button.focus({ preventScroll: true });
}

/** Move a tarefa da posição ``from`` para ``to``; a renumeração é só provisória. */
function _move(from, to, focusSelector) {
  if (_busy) return;
  if (from < 0 || from >= _tasks.length || to < 0 || to >= _tasks.length || from === to) return;
  const [task] = _tasks.splice(from, 1);
  _tasks.splice(to, 0, task);
  _touch();
  _paintList();
  _paintSide();
  _announce(`${task.titulo}: posição ${to + 1} de ${_tasks.length}. `
    + 'A numeração definitiva é recalculada pelo servidor ao salvar.');
  _focusIn(task.key, focusSelector);
}

/* ── ações ── */

function _touch() {
  _dirty = true;
}

function _setBusy(value) {
  _busy = value;
  _paintList();
  _paintSide();
  _paintFoot();
}

/** Redirecionamento programático: o ``_leaving`` evita que o ``canLeave`` o segure. */
function _goTo(hash) {
  _leaving = true;
  navigate(hash);
}

/** Leva a pessoa para a tela da fase certa; devolve ``true`` quando redirecionou. */
function _syncRoute(d) {
  // Já saindo (cadastro feito, redirecionamento em curso): não há o que sincronizar.
  if (_leaving) return true;
  const status = String((d || {}).status || '');
  if (status === QUEBRA_STATUS) return false;
  if (status === 'adr_entrevista') {
    // Rodada do Arquiteto reaberta: a entrevista da fase 2 é a tela certa.
    _goTo(`#/descobertas/${_id}/adr`);
  } else if (status === 'adr_revisao') {
    // Documentos de volta em revisão: PRD e ADR lado a lado.
    _goTo(`#/descobertas/${_id}/documentos`);
  } else if (status === 'rascunho' || status.startsWith('prd_')) {
    // Pilar reaberto (ou PRD ainda em aberto): a fase 1 é a tela certa.
    _goTo(`#/descobertas/${_id}`);
  } else {
    // 'concluida', 'abandonada': não há mais quebra para revisar.
    _goTo('#/descobertas');
  }
  return true;
}

/** Mescla o envelope ``{discovery, tasks}`` das rotas da quebra e repinta. */
function _apply(data) {
  const discovery = (data || {}).discovery || {};
  _detail = { ...(_detail || {}), ...discovery, tasks: (data || {}).tasks || [] };
  _tasks = _fromDetail(_detail);
  _juntar = Boolean(_detail.juntar);
  _editing.clear();
  _paint();
}

/** Gera a quebra: UMA chamada ao modelo; a falha do provedor não derruba a tela. */
async function _generate() {
  if (_busy) return;
  _setBusy(true);
  try {
    const data = await api.generateDiscoveryBreakdown(_id);
    if (!_root) return;
    _dirty = false;
    _apply(data);
    showToast('Quebra gerada: revise, reordene e marque o que vai para o backlog.');
  } catch (err) {
    // 502 do provedor ou 409 do teto de tokens: a descoberta continua em 'quebra'.
    showToast(err.message);
  } finally {
    if (_root) _setBusy(false);
  }
}

/** Salva a lista NA ORDEM DA TELA mais a chave 'juntar'; o servidor renumera e revalida. */
async function _save({ silent = false } = {}) {
  if (!_tasks.length) return false;
  try {
    const data = await api.saveDiscoveryBreakdown(_id, {
      tarefas: _tasks.map(_toBody),
      juntar: _juntar,
    });
    if (!_root) return false;
    _dirty = false;
    _apply(data);
    if (!silent) {
      showToast('Quebra salva. A numeração e as dependências foram recalculadas pelo servidor.');
    }
    return true;
  } catch (err) {
    showToast(err.message);
    return false;
  }
}

async function _runSave() {
  if (_busy || !_tasks.length) return;
  _setBusy(true);
  try {
    await _save({});
  } finally {
    if (_root) _setBusy(false);
  }
}

/** Cadastra as tarefas marcadas: as runs nascem PARADAS no backlog. */
async function _register() {
  if (_busy || !_tasks.length) return;
  const marked = _countMarked();
  if (!marked) {
    showToast('Marque pelo menos uma tarefa antes de cadastrar no backlog.');
    return;
  }
  // A confirmação diz quantas tarefas serão criadas e em qual repositório e branch (os dois
  // vêm do resumo da descoberta, nunca calculados aqui).
  const detail = _detail || {};
  const repo = repoShortName(detail.repo_url || '') || 'o repositório da descoberta';
  const branch = String(detail.base_branch || '').trim() || 'a branch base da descoberta';
  const quantas = marked === 1 ? '1 tarefa marcada' : `${marked} tarefas marcadas`;
  const onde = `Repositório: ${repo} · branch base: ${branch}.`;
  const ok = await confirmAction({
    title: _juntar
      ? `Cadastrar ${quantas} numa tarefa só?`
      : `Cadastrar ${quantas} no backlog?`,
    text: _juntar
      ? `${quantas}: tudo vira UMA run só, parada no backlog, com PRD.md e ADR.md nos anexos. `
        + `${onde} A descoberta é concluída.`
      : `${quantas}: cada uma vira uma run parada no backlog, com PRD.md e ADR.md nos anexos e `
        + `o título numerado. ${onde} Nada começa sozinho e a descoberta é concluída.`,
    confirmLabel: 'Cadastrar no backlog',
    tone: 'go',
  });
  if (!ok || !_root) return;
  _setBusy(true);
  try {
    // A edição na tela vai junto: o cadastro usa o que estiver gravado no servidor.
    if (_dirty && !(await _save({ silent: true }))) return;
    if (!_root) return;
    // A partir daqui o status vira 'concluida': o evento não deve redirecionar sozinho.
    _leaving = true;
    await api.registerDiscoveryBacklog(_id);
    showToast(_juntar
      ? 'Tarefa cadastrada no backlog, parada em A fazer, com PRD.md e ADR.md nos anexos.'
      : 'Tarefas cadastradas no backlog, paradas em A fazer, com PRD.md e ADR.md nos anexos.');
    navigate('#/');
  } catch (err) {
    // 409 (já cadastrada, sem tarefa marcada) ou falha de escrita: a tela continua de pé.
    _leaving = false;
    showToast(err.message);
  } finally {
    if (_root) _setBusy(false);
  }
}

/* ── carga e eventos ── */

/** Mescla o resumo que veio do barramento da descoberta. */
function _onEvent(discovery) {
  if (!_root || !discovery) return;
  const previous = _detail || {};
  const moved = previous.status !== discovery.status;
  _detail = { ...previous, ...discovery };
  // O evento é o fim da chamada ao modelo quando ele chega antes da resposta do POST.
  _busy = false;
  // Fase trocada pelo servidor: esta deixa de ser a tela certa.
  if (_syncRoute(_detail)) return;
  const editing = _dirty || _editing.size > 0;
  if (!editing) _juntar = Boolean(_detail.juntar);
  if (moved && !editing) {
    // Fase nova: o detalhe traz as tarefas de novo.
    _load();
    return;
  }
  _paintHead();
  _paintSide();
  _paintFoot();
}

async function _load() {
  const id = _id;
  let detail;
  try {
    detail = await api.fetchDiscovery(id);
  } catch (err) {
    if (!_root || _id !== id) return;
    _paintError(err.message);
    return;
  }
  if (!_root || _id !== id) return;
  _detail = detail;
  // A descoberta pode ter saído da fase 3 antes desta leitura: a tela certa é outra.
  if (_syncRoute(detail)) return;
  _tasks = _fromDetail(detail);
  _juntar = Boolean(detail.juntar);
  _editing.clear();
  _dirty = false;
  _leaving = false;
  document.title = `${detail.title || 'Descoberta'} · Esteira Agêntica`;
  _paint();

  // Descoberta encerrada e lida do banco não tem eventos para acompanhar.
  if (detail.last_event_id === undefined) return;
  // ``connectDiscoverySSE`` fecha o fluxo anterior antes de abrir o novo.
  connectDiscoverySSE(id, detail.last_event_id, {
    discovery: ({ discovery }) => _onEvent(discovery),
  }, () => {
    // Queda da conexão: busca o detalhe de novo, que reabre o fluxo. O ``_id`` guardado
    // segura a corrida com o unmount.
    setTimeout(() => {
      if (_root && _id === id) _load();
    }, RECONNECT_MS);
  });
}

export const discoveryQuebraScreen = {
  mount(root, params) {
    _root = root;
    _id = params.id;
    _detail = null;
    _nodes = null;
    _busy = false;
    _leaving = false;
    _tasks = [];
    _juntar = false;
    _dirty = false;
    _editing = new Set();
    _dragKey = null;
    document.title = 'Quebra em tarefas · Esteira Agêntica';
    _build(root);
    _paint();
    _load();
  },
  async canLeave() {
    if (_leaving || !_dirty) return true;
    return confirmAction({
      title: 'Sair com a quebra não salva?',
      text: 'A ordem, o texto e as marcações feitas aqui são descartados; a lista continua como o '
        + 'servidor gravou.',
      confirmLabel: 'Sair mesmo assim',
      tone: 'risk',
    });
  },
  unmount() {
    disconnectDiscoverySSE();
    _root = null;
    _id = null;
    _detail = null;
    _nodes = null;
    _busy = false;
    _tasks = [];
    _juntar = false;
    _dirty = false;
    _editing = new Set();
    _dragKey = null;
  },
};
