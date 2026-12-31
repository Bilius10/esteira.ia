/**
 * Tela da fase 1 da descoberta (rota ``#/descobertas/:id``): o PRD.
 *
 * À esquerda, a cobertura que o SERVIDOR calcula (nada é recalculado aqui), os seis pilares
 * e a saída para o Arquiteto; no centro, um cartão por pergunta da rodada aberta. As
 * respostas vão POR ÍNDICE, alinhadas a ``round.questions``: todas as perguntas são
 * renderizadas, sem corte nem reordenação.
 */
import * as api from './api.js';
import { confirmAction } from './confirm-modal.js';
import { navigate } from './router.js';
import { connectDiscoverySSE, disconnectDiscoverySSE } from './sse.js';
import { el, formatTokens, showToast } from './utils.js';

// Os pilares e o corte da fase 2 não são expostos pela API: ficam aqui como constantes, com
// os mesmos valores de app/processes/prd_rubric.py (PILLAR_DEFS, MIN_COVERAGE,
// MIN_PER_PILLAR, ITEMS_PER_PILLAR e TOTAL_ITEMS).
const PILLARS = [
  { id: '1', title: 'Problema' },
  { id: '2', title: 'Público-alvo' },
  { id: '3', title: 'Dados de apoio' },
  { id: '4', title: 'Hipótese' },
  { id: '5', title: 'Solução' },
  { id: '6', title: 'Métricas' },
];
const MIN_COVERAGE = 0.85;
const MIN_PER_PILLAR = 2;
const ITEMS_PER_PILLAR = 4;
const TOTAL_ITEMS = 24;
// Os dois textos vão gravados exatamente assim: o servidor os reconhece por prefixo
// (``UNKNOWN_ANSWERS`` e ``DECIDE_ANSWERS`` de app/processes/prd_rubric.py).
const UNKNOWN = 'Não sei';
const DECIDE = 'Decida por mim';

// Cada status da fase 2 tem a SUA tela: 'adr_entrevista' é a entrevista do ADR e
// 'adr_revisao' é a revisão dos documentos (PRD + ADR). Nos dois, esta tela entrega a pessoa.
const ADR_STATUSES = ['adr_entrevista', 'adr_revisao'];

const RECONNECT_MS = 3000;

let _root = null;
let _id = null;
let _detail = null;
let _nodes = null;
let _draft = [];       // uma posição por pergunta da rodada aberta
let _busy = false;     // chamada ao modelo em voo (start / respostas / aprovação)
let _leaving = false;
let _savedAt = null;   // hora do último rascunho gravado neste navegador

/** Leva a pessoa para a tela certa da fase 2 quando o servidor já moveu a descoberta.
 *
 * São duas: 'adr_entrevista' abre a entrevista do ADR (``#/descobertas/:id/adr``) e
 * 'adr_revisao' abre a revisão dos documentos (``#/descobertas/:id/documentos``).
 *
 * O ``_leaving`` é o mesmo truque do ``_send()``: sem ele o ``canLeave()`` seguraria este
 * redirecionamento programático. Devolve ``true`` quando navegou.
 */
function _toAdr(d) {
  if (!d || !ADR_STATUSES.includes(d.status)) return false;
  _leaving = true;
  navigate(d.status === 'adr_revisao'
    ? `#/descobertas/${_id}/documentos`
    : `#/descobertas/${_id}/adr`);
  return true;
}

/* ── leitura do detalhe ── */

/** A rodada aberta: a de maior ``n`` ainda sem ``answered_at``. */
function _openRound(d) {
  const open = ((d || {}).rounds || []).filter((r) => !r.answered_at);
  if (!open.length) return null;
  return open.reduce((best, r) => (r.n > best.n ? r : best), open[0]);
}

/** O markdown da versão corrente do PRD (maior ``version``); vazio quando não há documento. */
function _prdMarkdown(d) {
  const docs = ((d || {}).docs || []).filter((doc) => doc.kind === 'prd');
  if (!docs.length) return '';
  const current = docs.reduce((best, doc) => (doc.version > best.version ? doc : best), docs[0]);
  return current.markdown || '';
}

/** Quantos itens ainda faltam: o maior entre a falta de cobertura e a falta por pilar. */
function _missing(d) {
  const scores = (d || {}).prd_pillars || {};
  const closed = PILLARS.reduce((sum, p) => sum + Number(scores[p.id] || 0), 0);
  const byCoverage = Math.max(0, Math.ceil(MIN_COVERAGE * TOTAL_ITEMS) - closed);
  const byPillar = PILLARS.reduce(
    (sum, p) => sum + Math.max(0, MIN_PER_PILLAR - Number(scores[p.id] || 0)), 0);
  return Math.max(byCoverage, byPillar);
}

/** O título do pilar da pergunta, pelo primeiro caractere do item ('6b' → 'Métricas'). */
function _pillarTitle(item) {
  const pillar = PILLARS.find((p) => p.id === String(item || '').charAt(0));
  return pillar ? pillar.title : '';
}

function _itemWord(n) {
  return n === 1 ? 'item' : 'itens';
}

/* ── rascunho no navegador ── */

function _draftKey(n) {
  return `esteira:descoberta:${_id}:rodada:${n}`;
}

function _saveDraft() {
  const round = _openRound(_detail);
  if (!round) return;
  try {
    localStorage.setItem(_draftKey(round.n), JSON.stringify(_draft));
    _savedAt = Date.now();
    _paintSaved();
  } catch {
    // Sem localStorage (modo privado, cota): o rascunho só não é lembrado.
  }
}

function _clearDraft(n) {
  try {
    localStorage.removeItem(_draftKey(n));
  } catch {
    // Sem localStorage: nada a limpar.
  }
  _savedAt = null;
}

/** Recupera o rascunho da rodada; só vale quando o tamanho bate com o de perguntas. */
function _loadDraft(round) {
  const size = (round.questions || []).length;
  _draft = new Array(size).fill('');
  _savedAt = null;
  try {
    const raw = localStorage.getItem(_draftKey(round.n));
    const saved = raw ? JSON.parse(raw) : null;
    if (Array.isArray(saved) && saved.length === size) {
      _draft = saved.map((value) => (typeof value === 'string' ? value : ''));
    }
  } catch {
    // Rascunho corrompido ou sem localStorage: a rodada começa em branco.
  }
}

/* ── montagem da tela ── */

function _build(root) {
  const page = el('main', { class: 'page mid' });
  const heading = el('h1', { text: 'Descoberta' });
  const tokens = el('span', { class: 'small' });
  page.appendChild(el('div', { class: 'row between' }, heading, tokens));

  // ── barra lateral: cobertura, pilares e a saída para o Arquiteto ──
  const pct = el('b', { text: '0%' });
  const barFill = el('i');
  const side = el('aside', { class: 'disc-side' });
  side.appendChild(el('div', {},
    el('div', { class: 'disc-pct' }, pct, el('span', { text: 'de 85%' })),
    el('div', { class: 'bar' }, barFill)));
  const pillars = el('ul', { class: 'disc-pillars' });
  side.appendChild(pillars);

  const adr = el('button', { type: 'button', class: 'btn main', text: 'Ir para o ADR' });
  const missingText = el('span');
  const force = el('button', { type: 'button', class: 'btn text', text: 'liberar assim mesmo' });
  const missing = el('p', { class: 'small' }, missingText, ' ', force);
  side.appendChild(el('div', { class: 'disc-out' }, adr, missing));

  // ── centro: a rodada aberta ──
  const round = el('h2', { text: 'Rodada 1' });
  const cards = el('div', { class: 'disc-cards' });
  const md = el('pre', { class: 'disc-md', tabindex: '0', hidden: true });
  const footError = el('span', { class: 'errtxt', role: 'alert', hidden: true });
  const saved = el('span', { class: 'small', hidden: true });
  const seePrd = el('button', { type: 'button', class: 'btn text', 'aria-expanded': 'false', text: 'Ver o PRD' });
  const send = el('button', { type: 'button', class: 'btn main', text: 'Enviar respostas' });
  const foot = el('div', { class: 'disc-foot' }, footError, saved, seePrd, send);
  const center = el('section', {}, round, cards, md, foot);

  page.appendChild(el('div', { class: 'disc-prd' }, side, center));
  root.appendChild(page);

  adr.addEventListener('click', () => _approve(false));
  force.addEventListener('click', () => _approve(true));
  seePrd.addEventListener('click', () => {
    md.hidden = !md.hidden;
    seePrd.setAttribute('aria-expanded', String(!md.hidden));
  });
  send.addEventListener('click', () => _send());

  _nodes = {
    heading, tokens, pct, barFill, pillars, adr, missing, missingText, force,
    round, cards, md, saved, footError, seePrd, send,
  };
}

/* ── pintura ── */

function _paintHead() {
  const d = _detail || {};
  _nodes.heading.textContent = d.title || 'Descoberta';
  _nodes.tokens.textContent = `${formatTokens(d.tokens)} tokens`;
}

function _paintSide() {
  if (!_nodes) return;
  const d = _detail || {};
  // A porcentagem é sempre a do servidor (``prd_coverage``), nunca recalculada aqui.
  const percent = Math.round((d.prd_coverage || 0) * 100);
  _nodes.pct.textContent = `${percent}%`;
  _nodes.barFill.style.width = `${percent}%`;

  const scores = d.prd_pillars || {};
  _nodes.pillars.replaceChildren(...PILLARS.map((pillar) => {
    const value = Number(scores[pillar.id] ?? 0);
    const tone = value >= ITEMS_PER_PILLAR ? 'full' : (value > 0 ? 'part' : 'none');
    return el('li', {},
      el('span', { text: pillar.title }),
      el('span', { class: tone, text: `${value}/${ITEMS_PER_PILLAR}` }));
  }));

  // 'Ir para o ADR' só na revisão do PRD e com o corte atingido.
  const ready = Boolean(d.prd_ready) && d.status === 'prd_revisao';
  _nodes.adr.disabled = !ready || _busy;
  const n = _missing(d);
  _nodes.missingText.textContent = n === 1 ? 'Falta 1 item.' : `Faltam ${n} ${_itemWord(n)}.`;
  _nodes.missing.hidden = Boolean(d.prd_ready);
  _nodes.force.hidden = d.status !== 'prd_revisao' || !_prdMarkdown(d);
  _nodes.force.disabled = _busy;
}

function _paintSaved() {
  if (!_nodes) return;
  if (!_savedAt) {
    _nodes.saved.hidden = true;
    _nodes.saved.textContent = '';
    return;
  }
  const hour = new Date(_savedAt).toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit' });
  _nodes.saved.textContent = `Salvo ${hour}`;
  _nodes.saved.hidden = false;
}

function _skeletons() {
  return [0, 1, 2].map(() => el('div', { class: 'skel', style: 'height: 96px' }));
}

function _paintCenter() {
  if (!_nodes) return;
  const d = _detail;
  const markdown = _prdMarkdown(d);
  _nodes.seePrd.disabled = !markdown;
  _nodes.md.textContent = markdown;
  if (!markdown) {
    _nodes.md.hidden = true;
    _nodes.seePrd.setAttribute('aria-expanded', 'false');
  }

  // Chamada ao modelo em voo (ou primeira carga): esqueleto no lugar dos cartões.
  if (_busy || !d) {
    _nodes.round.hidden = !d;
    _nodes.cards.replaceChildren(..._skeletons());
    _nodes.send.disabled = true;
    _nodes.send.hidden = false;
    return;
  }

  const round = _openRound(d);
  if (!round) {
    _nodes.round.hidden = true;
    _nodes.send.hidden = true;
    _nodes.saved.hidden = true;
    if (d.status === 'rascunho') {
      // Start que falhou antes: dá para começar a entrevista daqui.
      const start = el('button', { type: 'button', class: 'btn main', text: 'Começar a entrevista' });
      start.addEventListener('click', () => _start());
      _nodes.cards.replaceChildren(start);
    } else {
      _nodes.cards.replaceChildren(el('p', { class: 'small', text: 'Nenhuma rodada aberta agora.' }));
    }
    return;
  }

  _nodes.round.textContent = `Rodada ${d.current_round || round.n}`;
  _nodes.round.hidden = false;
  _nodes.send.hidden = false;
  _nodes.send.disabled = false;
  // Todas as perguntas, na ordem exata da rodada: a resposta vai por índice.
  _nodes.cards.replaceChildren(...(round.questions || []).map((q, i) => _card(q, i)));
  _paintSaved();
}

function _paint() {
  if (!_nodes) return;
  _paintHead();
  _paintSide();
  _paintCenter();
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

/* ── cartão de uma pergunta ── */

function _card(question, index) {
  const tipo = String(question.tipo || 'texto');
  const card = el('div', { class: 'disc-card' });
  card.appendChild(el('p', { class: 'pilar', text: _pillarTitle(question.item) }));
  card.appendChild(el('h3', { text: String(question.texto || '') }));

  const answer = el('div', { class: 'disc-answer' });
  const unknown = el('button', { type: 'button', class: 'btn', 'aria-pressed': 'false', text: UNKNOWN });
  const decide = el('button', { type: 'button', class: 'btn go', 'aria-pressed': 'false', text: DECIDE });
  const chips = [];
  let control = null;
  let otherChip = null;

  /** Marca o que está ativo a partir da resposta gravada neste índice. */
  function sync() {
    const value = _draft[index] || '';
    const special = value === UNKNOWN || value === DECIDE;
    unknown.setAttribute('aria-pressed', String(value === UNKNOWN));
    decide.setAttribute('aria-pressed', String(value === DECIDE));
    for (const chip of chips) {
      const on = !special && value !== '' && chip.dataset.value === value;
      chip.classList.toggle('on', on);
      chip.setAttribute('aria-pressed', String(on));
    }
    if (otherChip) {
      const free = !special && value !== '' && !chips.some((chip) => chip.dataset.value === value);
      const on = free || (control !== null && !control.hidden);
      otherChip.classList.toggle('on', on);
      otherChip.setAttribute('aria-pressed', String(on));
    }
    // 'Não sei', 'Decida por mim' e as pílulas limpam o controle do cartão.
    if (control && (special || chips.some((chip) => chip.dataset.value === value))) control.value = '';
  }

  /** Grava a resposta do cartão (por índice), guarda o rascunho e repinta as marcas. */
  function set(value) {
    _draft[index] = value;
    _saveDraft();
    sync();
  }

  if (tipo === 'escolha') {
    const box = el('div', { class: 'disc-chips' });
    for (const option of question.opcoes || []) {
      const chip = el('button', { type: 'button', class: 'disc-chip', 'aria-pressed': 'false' });
      chip.textContent = String(option);
      chip.dataset.value = String(option);
      chip.addEventListener('click', () => {
        if (control) control.hidden = true;
        set(_draft[index] === chip.dataset.value ? '' : chip.dataset.value);
      });
      chips.push(chip);
      box.appendChild(chip);
    }
    control = el('input', {
      type: 'text',
      hidden: true,
      'aria-label': 'Outra resposta',
      placeholder: question.sugestao || 'escreva aqui',
    });
    otherChip = el('button', { type: 'button', class: 'disc-chip other', 'aria-pressed': 'false', text: 'Outra' });
    otherChip.addEventListener('click', () => {
      control.hidden = !control.hidden;
      if (control.hidden) {
        set('');
      } else {
        set(control.value.trim());
        control.focus();
      }
    });
    box.appendChild(otherChip);
    answer.append(box, control);
  } else {
    if (tipo === 'numero') {
      control = el('input', {
        type: 'number', 'aria-label': 'Resposta', placeholder: question.sugestao || '',
      });
    } else if (tipo === 'data') {
      control = el('input', {
        type: 'text',
        'aria-label': 'Resposta',
        placeholder: question.sugestao || 'AAAA-MM-DD ou DD/MM/AAAA',
      });
    } else {
      control = el('input', {
        type: 'text', 'aria-label': 'Resposta', placeholder: question.sugestao || 'escreva aqui',
      });
    }
    answer.appendChild(control);
  }

  control.addEventListener('input', () => set(control.value));
  unknown.addEventListener('click', () => set(_draft[index] === UNKNOWN ? '' : UNKNOWN));
  decide.addEventListener('click', () => set(_draft[index] === DECIDE ? '' : DECIDE));
  answer.append(unknown, decide);

  // Rascunho recuperado: texto livre volta para o controle (e revela o campo de 'Outra').
  const value = _draft[index] || '';
  if (value && value !== UNKNOWN && value !== DECIDE
      && !chips.some((chip) => chip.dataset.value === value)) {
    control.value = value;
    control.hidden = false;
  }
  card.appendChild(answer);
  sync();
  return card;
}

/* ── ações ── */

function _setBusy(value) {
  _busy = value;
  _paintSide();
  _paintCenter();
}

async function _start() {
  if (_busy) return;
  _setBusy(true);
  try {
    await api.startDiscovery(_id);
    await _load();
  } catch (err) {
    showToast(err.message);
  } finally {
    if (_root) _setBusy(false);
  }
}

async function _send() {
  const round = _openRound(_detail);
  if (!round || _busy) return;
  // Uma posição por pergunta, string vazia no que não foi respondido.
  const answers = (round.questions || []).map((q, i) => String(_draft[i] || ''));
  if (!answers.some((text) => text.trim())) {
    _nodes.footError.textContent = 'Responda pelo menos uma pergunta antes de enviar.';
    _nodes.footError.hidden = false;
    return;
  }
  _nodes.footError.textContent = '';
  _nodes.footError.hidden = true;
  _setBusy(true);
  try {
    await api.answerDiscoveryRound(_id, round.n, answers);
    _clearDraft(round.n);
    // Respostas entregues: a tela não segura mais a saída até a rodada nova chegar.
    _leaving = true;
    _draft = [];
    await _load();
  } catch (err) {
    showToast(err.message);
  } finally {
    if (_root) _setBusy(false);
  }
}

/** Aprova o PRD e leva a descoberta ao Arquiteto; com ``force``, abaixo do corte. */
async function _approve(force) {
  if (_busy) return;
  // O conteúdo tem min_length 1: vai sempre o markdown da versão corrente.
  const markdown = _prdMarkdown(_detail);
  if (!markdown) {
    showToast('O PRD ainda não foi escrito: envie as respostas da rodada.');
    return;
  }
  if (force) {
    const n = _missing(_detail);
    const ok = await confirmAction({
      title: 'Liberar o ADR assim mesmo?',
      text: `Ficam ${n} ${_itemWord(n)} em aberto; eles entram como perguntas em aberto no PRD.`,
      confirmLabel: 'Liberar assim mesmo',
      tone: 'go',
    });
    if (!ok || !_root) return;
  }
  _setBusy(true);
  try {
    await api.writeDiscoveryDoc(_id, 'prd', { content: markdown, approve: true, force });
    await _load();
  } catch (err) {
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
  const moved = previous.current_round !== discovery.current_round
    || previous.status !== discovery.status;
  _detail = { ...previous, ...discovery };
  // O evento é o fim da chamada ao modelo quando ele chega antes da resposta do POST.
  _busy = false;
  // PRD aprovado (ou conflito aceito): a fase 2 é a tela certa.
  if (_toAdr(_detail)) return;
  _paintHead();
  _paintSide();
  if (moved) {
    // Rodada (ou fase) nova: o detalhe traz as perguntas.
    _load();
    return;
  }
  _paintCenter();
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
  // A descoberta já está na fase 2: segue direto para a tela do ADR.
  if (_toAdr(detail)) return;
  const round = _openRound(detail);
  if (round) _loadDraft(round);
  else _draft = [];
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

export const discoveryPrdScreen = {
  mount(root, params) {
    _root = root;
    _id = params.id;
    _detail = null;
    _nodes = null;
    _draft = [];
    _busy = false;
    _leaving = false;
    _savedAt = null;
    document.title = 'Descoberta · Esteira Agêntica';
    _build(root);
    _paint();
    _load();
  },
  async canLeave() {
    if (_leaving || !_draft.some((answer) => String(answer || '').trim())) return true;
    return confirmAction({
      title: 'Sair com respostas não enviadas?',
      text: 'As respostas desta rodada ficam salvas neste navegador, mas não vão para o Produto.',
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
    _draft = [];
    _busy = false;
    _savedAt = null;
  },
};
