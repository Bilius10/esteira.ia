/**
 * Tela da fase 2 da descoberta (rota ``#/descobertas/:id/adr``): o ADR.
 *
 * À esquerda, as seções do MADR com o estado que o SERVIDOR calcula, a linha dos arquivos que
 * o Arquiteto leu do repositório e a saída 'Gerar o ADR'; no centro, os conflitos com o PRD
 * ainda em aberto e, abaixo deles, um cartão por pergunta da rodada aberta.
 *
 * NADA é recalculado no cliente: 'pronto', 'faltando', 'opcoes_incompletas' e os conflitos em
 * aberto vêm de ``summary.adr_ready``, ``adr_blocked`` e ``adr_conflitos`` e do card validado
 * em ``round.scorecard`` (achado com a mesma regra do ``_last_adr_card`` do servidor). As
 * respostas vão POR ÍNDICE, alinhadas a ``round.questions``: todas as perguntas são
 * renderizadas, sem corte nem reordenação.
 */
import * as api from './api.js';
import { confirmAction } from './confirm-modal.js';
import { navigate } from './router.js';
import { connectDiscoverySSE, disconnectDiscoverySSE } from './sse.js';
import { el, formatTokens, showToast } from './utils.js';

// As SEIS seções abaixo são só a lista da BARRA LATERAL (a da maquete). O servidor trabalha
// com as SETE de app/processes/adr_rubric.py (SECTION_DEFS): 'Mais informações' não aparece
// aqui. O contador 'Faltam N seções.' e o botão 'Gerar o ADR' saem de ``card.faltando`` e de
// ``summary.adr_ready``, que consideram as sete — nenhuma contagem de corte é feita no cliente.
const SECTIONS = [
  { key: 'contexto', title: 'Contexto' },
  { key: 'criterios', title: 'Critérios' },
  { key: 'opcoes', title: 'Opções' },
  { key: 'decisao', title: 'Decisão' },
  { key: 'consequencias', title: 'Consequências' },
  { key: 'confirmacao', title: 'Confirmação' },
];

// As SETE chaves do MADR com o título cheio, usado só no rótulo do cartão da pergunta
// (``question.item`` é a chave da seção a que a pergunta serve).
const SECTION_TITLES = {
  contexto: 'Contexto e problema',
  criterios: 'Critérios de decisão',
  opcoes: 'Opções consideradas',
  decisao: 'Decisão',
  consequencias: 'Consequências',
  confirmacao: 'Confirmação',
  mais_informacoes: 'Mais informações',
};

// 'Consequências' é composta: só conta como preenchida com AS DUAS partes (GOOD_KEY/BAD_KEY
// de app/processes/adr_rubric.py).
const GOOD = 'consequencias_boas';
const BAD = 'consequencias_ruins';

// O texto vai gravado exatamente assim: o servidor o reconhece por prefixo.
const DECIDE = 'Decida por mim';

// Os dois estados em que esta tela é a tela certa; em qualquer outro ela redireciona.
const ADR_STATUSES = ['adr_entrevista', 'adr_revisao'];

const RECONNECT_MS = 3000;

let _root = null;
let _id = null;
let _detail = null;
let _nodes = null;
let _draft = [];       // uma posição por pergunta da rodada aberta
let _busy = false;     // chamada ao modelo em voo (respostas / conflito / aprovação)
let _leaving = false;
let _savedAt = null;   // hora do último rascunho gravado neste navegador

/* ── leitura do detalhe ── */

/** A rodada aberta: a de maior ``n`` ainda sem ``answered_at``. */
function _openRound(d) {
  const open = ((d || {}).rounds || []).filter((r) => !r.answered_at);
  if (!open.length) return null;
  return open.reduce((best, r) => (r.n > best.n ? r : best), open[0]);
}

/** O card do ADR validado pelo servidor, ou ``{}``.
 *
 * Espelha o ``_last_adr_card`` de app/processes/discoveries.py: entre as rodadas da fase
 * ``adr``, a de maior ``n`` cujo ``scorecard`` é um objeto com a chave ``secoes`` — é ela que
 * distingue o card do ADR do scorecard da rubrica do PRD, já que os dois dividem a coluna.
 */
function _adrCard(d) {
  const rounds = ((d || {}).rounds || []).filter((r) => {
    if (r.phase !== 'adr') return false;
    const card = r.scorecard;
    return Boolean(card) && typeof card === 'object' && 'secoes' in card;
  });
  if (!rounds.length) return {};
  const last = rounds.reduce((best, r) => (r.n > best.n ? r : best), rounds[0]);
  return last.scorecard || {};
}

/** O markdown da versão corrente do ADR (maior ``version``); vazio quando não há documento. */
function _adrMarkdown(d) {
  const docs = ((d || {}).docs || []).filter((doc) => doc.kind === 'adr');
  if (!docs.length) return '';
  const current = docs.reduce((best, doc) => (doc.version > best.version ? doc : best), docs[0]);
  return current.markdown || '';
}

/** Os conflitos com o PRD ainda sem decisão: o resumo do servidor, ou o card como reserva. */
function _openConflicts(d, card) {
  const fromSummary = (d || {}).adr_conflitos;
  if (Array.isArray(fromSummary)) return fromSummary;
  const conflicts = (card || {}).conflitos;
  if (!Array.isArray(conflicts)) return [];
  return conflicts.filter((conflict) => !String((conflict || {}).decisao || '').trim());
}

/** O estado de uma seção na barra lateral: ``{ text, tone }``.
 *
 * Nenhum corte é decidido aqui — isto é leitura do que o servidor já gravou em ``secoes`` e
 * ``opcoes``. A fração só existe em 'Opções': completas (com prós E contras) sobre o total.
 */
function _sectionState(card, key) {
  const secoes = (card || {}).secoes || {};
  if (key === 'opcoes') {
    const options = (card || {}).opcoes || [];
    const total = options.length;
    if (total === 0) return { text: '—', tone: 'none' };
    const completas = options.filter(
      (option) => ((option || {}).pros || []).length && ((option || {}).contras || []).length,
    ).length;
    if (completas === total) return { text: '✓', tone: 'full' };
    return { text: `${completas}/${total}`, tone: 'part' };
  }
  if (key === 'consequencias') {
    const ok = String(secoes[GOOD] || '').trim() && String(secoes[BAD] || '').trim();
    return ok ? { text: '✓', tone: 'full' } : { text: '—', tone: 'none' };
  }
  return String(secoes[key] || '').trim()
    ? { text: '✓', tone: 'full' }
    : { text: '—', tone: 'none' };
}

/** Os trechos de arquivo que o Arquiteto leu (``{ file, start, end, why }``). */
function _excerpts(card) {
  const excerpts = (card || {}).trechos;
  return Array.isArray(excerpts) ? excerpts : [];
}

/** Quantos arquivos distintos o Arquiteto leu do repositório. */
function _readFiles(card) {
  const files = new Set();
  for (const excerpt of _excerpts(card)) {
    const file = String((excerpt || {}).file || '').trim();
    if (file) files.add(file);
  }
  return files.size;
}

/** 'Falta 1 seção.' / 'Faltam N seções.', direto de ``card.faltando`` (lista do servidor). */
function _missingText(card) {
  const n = ((card || {}).faltando || []).length;
  return n === 1 ? 'Falta 1 seção.' : `Faltam ${n} seções.`;
}

/* ── rascunho no navegador ── */

// A mesma chave da fase 1: o ``n`` da rodada é sequencial entre as fases, então não colide.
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

  // ── migalhas das fases: só o PRD é link (a fase 1 tem tela; quebra e backlog não) ──
  page.appendChild(el('nav', { class: 'disc-steps', 'aria-label': 'Fases da descoberta' },
    el('span', { text: 'Contexto ✓' }),
    el('span', { class: 'sep', text: '›' }),
    el('a', { href: `#/descobertas/${_id}`, text: 'PRD ✓' }),
    el('span', { class: 'sep', text: '›' }),
    el('span', { class: 'on', 'aria-current': 'page', text: 'ADR' }),
    el('span', { class: 'sep', text: '›' }),
    el('span', { class: 'next', text: 'Quebra' }),
    el('span', { class: 'sep', text: '›' }),
    el('span', { class: 'next', text: 'Backlog' })));

  // ── barra lateral: as seções, os arquivos lidos e a saída 'Gerar o ADR' ──
  const side = el('aside', { class: 'disc-side' });
  const sections = el('ul', { class: 'disc-pillars' });
  side.appendChild(sections);

  const readText = el('span');
  const filesBtn = el('button', { type: 'button', class: 'btn text', 'aria-expanded': 'false', text: 'Ver' });
  const files = el('ul', { class: 'disc-files', hidden: true });
  const read = el('div', { class: 'disc-read' }, readText, ' ', filesBtn, files);
  side.appendChild(read);

  const generate = el('button', { type: 'button', class: 'btn main', text: 'Gerar o ADR' });
  const missing = el('p', { class: 'small' });
  side.appendChild(el('div', { class: 'disc-out' }, generate, missing));

  // ── centro: os conflitos em aberto e a rodada ──
  const round = el('h2', { text: 'Rodada 1' });
  const cards = el('div', { class: 'disc-cards' });
  const md = el('pre', { class: 'disc-md', tabindex: '0', hidden: true });
  const footError = el('span', { class: 'errtxt', role: 'alert', hidden: true });
  const saved = el('span', { class: 'small', hidden: true });
  const seeAdr = el('button', { type: 'button', class: 'btn text', 'aria-expanded': 'false', text: 'Ver o ADR' });
  const send = el('button', { type: 'button', class: 'btn main', text: 'Enviar respostas' });
  const foot = el('div', { class: 'disc-foot' }, footError, saved, seeAdr, send);
  const center = el('section', {}, round, cards, md, foot);

  page.appendChild(el('div', { class: 'disc-prd' }, side, center));
  root.appendChild(page);

  generate.addEventListener('click', () => _approve());
  filesBtn.addEventListener('click', () => {
    files.hidden = !files.hidden;
    filesBtn.setAttribute('aria-expanded', String(!files.hidden));
  });
  seeAdr.addEventListener('click', () => {
    md.hidden = !md.hidden;
    seeAdr.setAttribute('aria-expanded', String(!md.hidden));
  });
  send.addEventListener('click', () => _send());

  _nodes = {
    heading, tokens, sections, read, readText, filesBtn, files, generate, missing,
    round, cards, md, saved, footError, seeAdr, send,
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
  const card = _adrCard(d);

  // O estado de cada seção é leitura do card do servidor (✓ / fração / —).
  _nodes.sections.replaceChildren(...SECTIONS.map((section) => {
    const state = _sectionState(card, section.key);
    return el('li', {},
      el('span', { text: section.title }),
      el('span', { class: state.tone, text: state.text }));
  }));

  // A linha dos arquivos que o Arquiteto leu do repositório.
  const readFiles = _readFiles(card);
  _nodes.read.hidden = readFiles === 0;
  _nodes.readText.textContent = readFiles === 1
    ? 'Leu 1 arquivo do repositório.'
    : `Leu ${readFiles} arquivos do repositório.`;
  _nodes.files.replaceChildren(..._excerpts(card).map((excerpt) => {
    const label = `${(excerpt || {}).file}:${(excerpt || {}).start}-${(excerpt || {}).end}`;
    const why = String((excerpt || {}).why || '').trim();
    return el('li', { text: why ? `${label} — ${why}` : label });
  }));

  // 'Gerar o ADR' só na revisão, com o corte do servidor atingido e o documento escrito.
  const ready = Boolean(d.adr_ready) && d.status === 'adr_revisao' && Boolean(_adrMarkdown(d));
  _nodes.generate.disabled = !ready || _busy;
  _nodes.missing.textContent = _missingText(card);
  _nodes.missing.hidden = Boolean(d.adr_ready);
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
  const markdown = _adrMarkdown(d);
  _nodes.seeAdr.disabled = !markdown;
  _nodes.md.textContent = markdown;
  if (!markdown) {
    _nodes.md.hidden = true;
    _nodes.seeAdr.setAttribute('aria-expanded', 'false');
  }

  // Chamada ao modelo em voo (ou primeira carga): esqueleto no lugar dos cartões.
  if (_busy || !d) {
    _nodes.round.hidden = !d;
    _nodes.cards.replaceChildren(..._skeletons());
    _nodes.send.disabled = true;
    _nodes.send.hidden = false;
    return;
  }

  // Os conflitos com o PRD vêm antes das perguntas: a fase fica parada até a pessoa decidir.
  const items = _openConflicts(d, _adrCard(d)).map((conflict) => _conflictCard(conflict));

  const round = _openRound(d);
  if (!round) {
    _nodes.round.hidden = true;
    _nodes.send.hidden = true;
    _nodes.saved.hidden = true;
    if (!items.length) {
      items.push(el('p', { class: 'small', text: 'Nenhuma rodada aberta agora.' }));
    }
    _nodes.cards.replaceChildren(...items);
    return;
  }

  _nodes.round.textContent = `Rodada ${d.current_round || round.n}`;
  _nodes.round.hidden = false;
  _nodes.send.hidden = false;
  _nodes.send.disabled = false;
  // Todas as perguntas, na ordem exata da rodada: a resposta vai por índice.
  for (const [i, question] of (round.questions || []).entries()) {
    items.push(_questionCard(question, i));
  }
  _nodes.cards.replaceChildren(...items);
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

/* ── cartão de um conflito com o PRD ── */

/** O cartão amarelo de um conflito em aberto: reabrir o pilar do PRD ou aceitar e seguir. */
function _conflictCard(conflict) {
  const card = el('div', { class: 'disc-card conflict' });
  card.appendChild(el('p', { class: 'pilar', text: `Conflito com o PRD · ${conflict.secao}` }));
  card.appendChild(el('h3', { text: String(conflict.descricao || '') }));
  const question = String(conflict.pergunta || '').trim();
  if (question) card.appendChild(el('p', { class: 'small', text: question }));

  const reopen = el('button', {
    type: 'button', class: 'btn go', text: `Reabrir ${conflict.secao}`,
  });
  const accept = el('button', { type: 'button', class: 'btn', text: 'Aceitar e seguir' });
  reopen.disabled = _busy;
  accept.disabled = _busy;
  reopen.addEventListener('click', () => _decide(conflict, 'reabrir'));
  accept.addEventListener('click', () => _decide(conflict, 'aceitar'));
  card.appendChild(el('div', { class: 'disc-acts' }, reopen, accept));
  return card;
}

/* ── cartão de uma pergunta ── */

/** Os prós e contras da opção, quando o título casa com uma entrada de ``card.opcoes``. */
function _whyLine(title) {
  const options = (_adrCard(_detail) || {}).opcoes || [];
  const key = String(title || '').trim().toLowerCase();
  const match = options.find(
    (option) => String((option || {}).titulo || '').trim().toLowerCase() === key);
  if (!match) return null;
  const pros = (match.pros || []).filter((text) => String(text || '').trim());
  const cons = (match.contras || []).filter((text) => String(text || '').trim());
  if (!pros.length && !cons.length) return null;
  return el('p', { class: 'disc-why' },
    pros.length ? el('span', { class: 'pros', text: `+ ${pros.join(' · ')}` }) : null,
    cons.length ? el('span', { class: 'cons', text: `− ${cons.join(' · ')}` }) : null);
}

function _questionCard(question, index) {
  const tipo = String(question.tipo || 'texto');
  const card = el('div', { class: 'disc-card' });
  card.appendChild(el('p', { class: 'pilar', text: SECTION_TITLES[question.item] || '' }));
  card.appendChild(el('h3', { text: String(question.texto || '') }));

  if (tipo === 'escolha') {
    // Decisão: as opções lado a lado, cada uma com a linha de prós e contras do card.
    const box = el('div', { class: 'disc-options' });
    const buttons = [];

    /** Marca a opção gravada neste índice. */
    function sync() {
      const value = _draft[index] || '';
      for (const button of buttons) {
        const on = value !== '' && button.dataset.value === value;
        button.classList.toggle('on', on);
        button.setAttribute('aria-pressed', String(on));
      }
    }

    for (const option of question.opcoes || []) {
      const title = String(option);
      const button = el('button', { type: 'button', class: 'disc-option', 'aria-pressed': 'false' });
      button.dataset.value = title;
      button.appendChild(el('b', { text: title }));
      const why = _whyLine(title);
      if (why) button.appendChild(why);
      button.addEventListener('click', () => {
        _draft[index] = _draft[index] === title ? '' : title;
        _saveDraft();
        sync();
      });
      buttons.push(button);
      box.appendChild(button);
    }
    sync();
    card.appendChild(box);
    return card;
  }

  // Pergunta aberta: o campo e a saída 'Decida por mim'.
  const control = el('input', {
    type: tipo === 'numero' ? 'number' : 'text',
    'aria-label': 'Resposta',
    placeholder: question.sugestao || 'escreva aqui',
  });
  const decide = el('button', { type: 'button', class: 'btn go', 'aria-pressed': 'false', text: DECIDE });

  function sync() {
    const marked = (_draft[index] || '') === DECIDE;
    decide.setAttribute('aria-pressed', String(marked));
    // 'Decida por mim' limpa o campo: a resposta gravada é só o texto do servidor.
    if (marked) control.value = '';
  }

  control.addEventListener('input', () => {
    _draft[index] = control.value;
    _saveDraft();
    sync();
  });
  decide.addEventListener('click', () => {
    _draft[index] = _draft[index] === DECIDE ? '' : DECIDE;
    _saveDraft();
    sync();
  });

  // Rascunho recuperado: o texto livre volta para o campo.
  const value = _draft[index] || '';
  if (value && value !== DECIDE) control.value = value;
  sync();
  card.appendChild(el('div', { class: 'disc-answer' }, control, decide));
  return card;
}

/* ── ações ── */

function _setBusy(value) {
  _busy = value;
  _paintSide();
  _paintCenter();
}

/** Redirecionamento programático: o ``_leaving`` evita que o ``canLeave`` o segure. */
function _goTo(hash) {
  _leaving = true;
  navigate(hash);
}

/** Leva a pessoa para a tela da fase certa; devolve ``true`` quando redirecionou. */
function _syncRoute(d) {
  const status = String((d || {}).status || '');
  if (ADR_STATUSES.includes(status)) return false;
  if (status === 'prd_entrevista' || status === 'prd_revisao' || status === 'rascunho') {
    // Conflito reaberto (ou PRD ainda em aberto): a fase 1 é a tela certa.
    _goTo(`#/descobertas/${_id}`);
  } else {
    // 'quebra', 'concluida', 'abandonada': a fase 3 ainda não tem tela.
    _goTo('#/descobertas');
  }
  return true;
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

/** Registra a decisão da pessoa sobre um conflito com o PRD ('reabrir' | 'aceitar'). */
async function _decide(conflict, decisao) {
  if (_busy) return;
  if (decisao === 'reabrir') {
    const ok = await confirmAction({
      title: `Reabrir ${conflict.secao}?`,
      text: 'Só este pilar volta a ser perguntado; o resto do PRD e o ADR já escrito ficam como estão.',
      confirmLabel: 'Reabrir a seção',
      tone: 'go',
    });
    if (!ok || !_root) return;
  }
  _setBusy(true);
  try {
    const data = await api.decideDiscoveryConflict(_id, conflict.pilar, decisao);
    if (!_root) return;
    const status = String(((data || {}).discovery || {}).status || '');
    if (status === 'prd_entrevista' || status === 'prd_revisao') {
      // Pilar reaberto: a rodada nova é de Produto, na tela da fase 1.
      _goTo(`#/descobertas/${_id}`);
      return;
    }
    await _load();
  } catch (err) {
    showToast(err.message);
  } finally {
    if (_root) _setBusy(false);
  }
}

/** Aprova o ADR da versão corrente; aqui não há ``force``: o 409 do servidor vai ao toast. */
async function _approve() {
  if (_busy) return;
  const markdown = _adrMarkdown(_detail);
  if (!markdown) {
    showToast('O ADR ainda não foi escrito: envie as respostas da rodada.');
    return;
  }
  _setBusy(true);
  try {
    await api.writeDiscoveryDoc(_id, 'adr', { content: markdown, approve: true });
    showToast('ADR aprovado. A descoberta seguiu para a quebra em tarefas.');
    // A fase 3 ainda não tem tela: a lista é o destino.
    _goTo('#/descobertas');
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
  // Fase trocada pelo servidor (pilar reaberto, ADR aprovado): esta deixa de ser a tela certa.
  if (_syncRoute(_detail)) return;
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
  // A descoberta pode ter saído da fase 2 antes desta leitura: a tela certa é outra.
  if (_syncRoute(detail)) return;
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

export const discoveryAdrScreen = {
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
      text: 'As respostas desta rodada ficam salvas neste navegador, mas não vão para o Arquiteto.',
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
